import errno
import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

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
