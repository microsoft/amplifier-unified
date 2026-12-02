import errno
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from test_consumer_composition import selected, asset

spec = importlib.util.spec_from_file_location('composed_smoke', Path(__file__).parents[1] / 'scripts/smoke_composed_release.py')
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


def inputs(tmp_path):
    app, runtime, manifest, recipe, _, _ = selected(tmp_path)
    path = tmp_path / 'recipe.json'
    path.write_text(json.dumps(recipe))
    urls = {asset(p)['url']: p.read_bytes() for p in (app, runtime, manifest, path)}

    def fetch(item, destination):
        body = urls[item['url']]
        assert len(body) == item['size'] and hashlib.sha256(body).hexdigest() == item['sha256']
        destination.write_bytes(body)
        return destination

    return asset(path), urls.__getitem__, fetch


def result(version='1.0.0', **changes):
    value = dict(ok=True, version=version, isolated=True, packageInEnvironment=True,
                 frontendPresent=True, loginAvailable=True, workerImportsAvailable=True)
    value.update(changes)
    return SimpleNamespace(returncode=0, stdout='AMPLIFIER_UPDATE_PROBE=' + json.dumps(value))


def test_smoke_uses_public_bytes_isolated_native_python_and_removes_temporary_files(tmp_path, monkeypatch):
    artifact, read, fetch = inputs(tmp_path)
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'kept-host'))
    observed = {}

    def execute(command, **kwargs):
        observed.update(command=command, **kwargs)
        assert command[1:4] == ['-B', '-I', '-c']
        assert command[0].startswith(str(kwargs['cwd'] / 'payload'))
        assert not kwargs['env']['AMPLIFIER_HOME'].startswith(str(tmp_path / 'kept-host'))
        assert not (tmp_path / 'kept-host').exists()
        return result()

    receipt = smoke.smoke(artifact, read=read, fetch=fetch, execute=execute, native_target=lambda: 'linux-x86_64')
    assert receipt['status'] == 'passed'
    assert receipt['recipeSha256'] == artifact['sha256']
    assert all(receipt['checks'].values())
    assert receipt['temporaryFilesRemoved'] and not observed['cwd'].exists()
    assert str(tmp_path) not in json.dumps(receipt)


def test_smoke_composes_below_an_aliased_temporary_parent_and_cleans_only_its_folder(tmp_path, monkeypatch):
    artifact, read, fetch = inputs(tmp_path)
    parent = tmp_path / 'temporary-parent'
    parent.mkdir()
    kept = parent / 'kept.txt'
    kept.write_text('outside the smoke operation')
    alias = tmp_path / 'temporary-alias'
    try:
        alias.symlink_to(parent, target_is_directory=True)
    except OSError as error:
        if error.errno in {errno.EACCES, errno.EPERM, errno.ENOTSUP} or getattr(error, 'winerror', None) == 1314:
            pytest.skip('This host does not permit directory symlinks')
        raise
    monkeypatch.setattr(smoke.tempfile, 'tempdir', str(alias))
    observed = []

    def execute(command, **kwargs):
        observed.append(kwargs['cwd'])
        assert kwargs['cwd'].parent == parent.resolve()
        return result()

    receipt = smoke.smoke(artifact, read=read, fetch=fetch, execute=execute,
                          native_target=lambda: 'linux-x86_64')
    assert receipt['status'] == 'passed' and all(receipt['checks'].values())
    assert len(observed) == 1 and not observed[0].exists()
    assert receipt['temporaryFilesRemoved']
    assert alias.is_symlink() and kept.read_text() == 'outside the smoke operation'
    assert list(parent.iterdir()) == [kept]


@pytest.mark.parametrize('invalid', ['public-recipe', 'wrong-platform', 'probe', 'different-version', 'mutated-payload'])
def test_smoke_refuses_changed_bytes_wrong_platform_or_failed_probe(tmp_path, invalid):
    artifact, read, fetch = inputs(tmp_path)
    called = []

    def execute(command, **kwargs):
        called.append(command)
        if invalid == 'mutated-payload':
            Path(command[0]).write_bytes(b'changed by probe')
        return result(version='9.0.0' if invalid == 'different-version' else '1.0.0', ok=invalid != 'probe')

    if invalid == 'public-recipe':
        original = read
        read = lambda url: original(url) + b' '
    with pytest.raises((ValueError, RuntimeError)):
        smoke.smoke(artifact, read=read, fetch=fetch, execute=execute,
                    native_target=lambda: 'darwin-aarch64' if invalid == 'wrong-platform' else 'linux-x86_64')
    assert bool(called) == (invalid not in {'public-recipe', 'wrong-platform'})


def matrix_inputs(tmp_path, monkeypatch, change=None):
    _, _, _, original, _, _ = selected(tmp_path)
    targets = sorted(smoke.RUNNERS)
    root = tmp_path / 'selected-source'
    root.mkdir()
    (root / 'pyproject.toml').write_text('[tool.amplifier.release]\nnative_delivery = true\n'
        'independent_platforms = true\nnative_targets = ' + json.dumps(targets) + '\n')
    monkeypatch.setattr(smoke.subprocess, 'check_output', lambda command, **kwargs: 'a' * 40 + '\n')
    recipes = {}
    for target in targets:
        recipe = copy.deepcopy(original)
        recipe['target'] = target
        # Target runtimes remain independent even when the application is shared.
        for key in ('runtime', 'manifest'):
            recipe[key]['url'] = recipe[key]['url'].rsplit('/', 1)[0] + '/' + target + '-' + key + '.zip'
        recipes[target] = recipe
    first = targets[0]
    if change == 'version':
        recipes[first]['version'] = '1.0.1'
    elif change == 'revision':
        recipes[first]['revision'] = 'b' * 40
    elif change == 'application':
        recipes[first]['application']['sha256'] = 'b' * 64
    elif change == 'target':
        recipes[first]['target'] = targets[1]
    listing = {'schemaVersion': 1, 'kind': 'amplifier-release-channels',
               'channels': {name: {} for name in smoke.release_channels.CHANNELS}}
    bodies = {}
    for target, recipe in recipes.items():
        raw = json.dumps(recipe).encode()
        url = original['application']['url'].rsplit('/', 1)[0] + '/recipe-' + target + '.json'
        listing['channels']['experimental'][target] = {
            'url': url, 'sha256': hashlib.sha256(raw).hexdigest(), 'size': len(raw)}
        bodies[url] = raw
    if change == 'missing':
        del listing['channels']['experimental'][first]
    if change == 'changed-bytes':
        bodies[listing['channels']['experimental'][first]['url']] += b' '
    captured = json.dumps(listing).encode()
    calls = []

    def read(url):
        calls.append(url)
        if url == smoke.release_channels.CATALOG_URL:
            assert calls.count(url) == 1, 'Do not reselect a moving channel for each platform'
            return captured
        return bodies[url]

    return root, read, calls, listing, captured


def test_matrix_freezes_one_channel_and_selects_every_declared_target_with_one_common_app(tmp_path, monkeypatch):
    root, read, calls, listing, captured = matrix_inputs(tmp_path, monkeypatch)
    selection = smoke.matrix_selection(version='1.0.0', revision='a' * 40, root=root, read=read)
    rows = selection['matrix']['include']
    assert len(rows) == 6 and {row['target'] for row in rows} == set(listing['channels']['experimental'])
    assert next(row for row in rows if row['target'] == 'windows-aarch64')['runner'] == 'windows-11-arm'
    assert selection['version'] == '1.0.0' and selection['revision'] == 'a' * 40
    assert selection['catalogSha256'] == hashlib.sha256(captured).hexdigest()
    assert len(calls) == 7 and calls[0] == smoke.release_channels.CATALOG_URL
    for row in rows:
        assert row['runner'] == smoke.RUNNERS[row['target']]
        assert {key: row['recipe_' + key] for key in ('url', 'sha256', 'size')} == listing['channels']['experimental'][row['target']]


@pytest.mark.parametrize('invalid', ['missing', 'version', 'revision', 'application', 'target', 'changed-bytes'])
def test_matrix_refuses_incomplete_or_different_release_before_any_native_job(tmp_path, monkeypatch, invalid):
    root, read, _, _, _ = matrix_inputs(tmp_path, monkeypatch, invalid)
    with pytest.raises(ValueError):
        smoke.matrix_selection(version='1.0.0', revision='a' * 40, root=root, read=read)


def test_matrix_uses_selected_source_declarations_and_refuses_later_checkout(tmp_path, monkeypatch):
    root, read, calls, _, _ = matrix_inputs(tmp_path, monkeypatch)
    monkeypatch.setattr(smoke.subprocess, 'check_output', lambda command, **kwargs: 'b' * 40 + '\n')
    with pytest.raises(ValueError, match='target declarations'):
        smoke.matrix_selection(version='1.0.0', revision='a' * 40, root=root, read=read)
    assert calls == []


@pytest.mark.parametrize('selection', [
    {'version': '1.0.0'}, {'revision': 'a' * 40}, {'version': 'main', 'revision': 'a' * 40},
    {'version': '1.0.0', 'revision': 'main'},
    {'version': '1.0.0', 'revision': 'a' * 40, 'artifact': {}},
])
def test_matrix_rejects_mixed_or_incomplete_selection_without_network(selection):
    with pytest.raises(ValueError, match='one composed release'):
        smoke.matrix_selection(**selection, read=lambda _: pytest.fail('No network for malformed selection'))


def test_matrix_preserves_single_exact_recipe_without_channel_or_source_selection(tmp_path, monkeypatch):
    artifact, read, _ = inputs(tmp_path)
    monkeypatch.setattr(smoke.subprocess, 'check_output', lambda *a, **kw: pytest.fail('No source selection'))
    selection = smoke.matrix_selection(artifact=artifact, target='linux-x86_64', read=read)
    assert selection['catalogSha256'] is None
    assert selection['matrix']['include'] == [{'target': 'linux-x86_64', 'runner': 'ubuntu-24.04',
        'recipe_url': artifact['url'], 'recipe_sha256': artifact['sha256'], 'recipe_size': artifact['size']}]


def test_matrix_cli_emits_only_captured_rows_and_does_not_run_native_smoke(tmp_path, monkeypatch, capsys):
    root, read, _, _, _ = matrix_inputs(tmp_path, monkeypatch)
    real_selection = smoke.matrix_selection
    monkeypatch.setattr(smoke, 'matrix_selection', lambda **kwargs: real_selection(**kwargs, root=root, read=read))
    monkeypatch.setattr(smoke, 'smoke', lambda *a, **kw: pytest.fail('Selection never runs native smoke'))
    output = tmp_path / 'github-output'
    smoke.main(['--matrix-version', '1.0.0', '--matrix-revision', 'a' * 40, '--matrix-output', str(output)])
    summary = json.loads(capsys.readouterr().out)
    assert json.loads(output.read_text().removeprefix('matrix=')) == summary['matrix']
    assert len(summary['matrix']['include']) == 6


def test_native_smoke_cli_keeps_its_existing_exact_recipe_and_receipt(tmp_path, monkeypatch):
    artifact, _, _ = inputs(tmp_path)
    called = []
    monkeypatch.setattr(smoke, 'smoke', lambda value: called.append(value) or {'status': 'passed'})
    output = tmp_path / 'smoke.json'
    smoke.main(['--recipe-url', artifact['url'], '--recipe-sha256', artifact['sha256'],
                '--recipe-size', str(artifact['size']), '--output', str(output)])
    assert called == [artifact] and json.loads(output.read_text()) == {'status': 'passed'}


def test_native_smoke_cli_retains_failure_receipt_for_invalid_recipe(tmp_path):
    output = tmp_path / 'smoke.json'
    with pytest.raises(ValueError, match='official immutable release asset'):
        smoke.main(['--recipe-url', 'https://other.example/recipe.json', '--recipe-sha256', 'a' * 64,
                    '--recipe-size', '123', '--output', str(output)])
    assert json.loads(output.read_text()) == {'schemaVersion': 1, 'scope': 'public-composed-package',
        'status': 'failed', 'recipeSha256': 'a' * 64, 'errorType': 'ValueError'}


def test_native_matrix_runs_all_results_with_exact_per_target_receipts():
    workflow = yaml.load((Path(__file__).parents[1] / '.github/workflows/post-release.yml').read_text(), Loader=yaml.BaseLoader)
    selection = workflow['jobs']['composed-selection']
    assert "github.ref == 'refs/heads/main'" in selection['if']
    checkout = selection['steps'][0]
    assert checkout['with'] == {'ref': '${{ inputs.composed_revision || github.sha }}', 'persist-credentials': 'false'}
    job = workflow['jobs']['composed-package']
    assert job['needs'] == 'composed-selection'
    assert job['if'] == "needs.composed-selection.result == 'success'"
    assert job['strategy'] == {'fail-fast': 'false', 'matrix': '${{ fromJSON(needs.composed-selection.outputs.matrix) }}'}
    assert job['runs-on'] == '${{ matrix.runner }}'
    probe = next(step for step in job['steps'] if 'scripts/smoke_composed_release.py' in step.get('run', ''))
    assert probe['env'] == {key: '${{ matrix.' + value + ' }}' for key, value in (
        ('RECIPE_URL', 'recipe_url'), ('RECIPE_SHA256', 'recipe_sha256'), ('RECIPE_SIZE', 'recipe_size'))}
    upload = job['steps'][-1]
    assert upload['with']['name'] == 'public-composed-package-${{ matrix.target }}'
    assert upload['if'] == 'always()' and upload['with']['if-no-files-found'] == 'error'
    for owner in ('resolve', 'report'):
        assert "inputs.composed_version == ''" in workflow['jobs'][owner]['if']
        assert "inputs.composed_revision == ''" in workflow['jobs'][owner]['if']
