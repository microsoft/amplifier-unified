import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import pytest

shared = pytest.importorskip('amplifier_foundation.sources.shared')
from amplifier_web.update_sources import bindings, stage_binding, store_environment


def git(root, *args):
    return subprocess.check_output(['git', *args], cwd=root, text=True).strip()


def checkout(root, revision=None):
    root.mkdir(parents=True)
    git(root, 'init', '-b', 'main')
    git(root, 'config', 'user.name', 'Fixture')
    git(root, 'config', 'user.email', 'fixture@example.invalid')
    (root / 'bundle.md').write_text('old')
    git(root, 'add', '.')
    git(root, 'commit', '-m', 'fixture')
    revision = git(root, 'rev-parse', 'HEAD')
    (root / '.amplifier_cache_meta.json').write_text(json.dumps({'git_url': 'https://example.invalid/repo', 'ref': 'main', 'commit': revision}))
    return revision


@pytest.mark.asyncio
async def test_imports_preserve_shared_object_and_worker_policy(tmp_path, monkeypatch):
    home = tmp_path / 'app'
    source = tmp_path / 'source'
    checkout(source)
    (source / 'fixture_module.py').write_text('value = 42\n')
    git(source, 'add', 'fixture_module.py')
    git(source, 'commit', '-m', 'importable module')
    revision = git(source, 'rev-parse', 'HEAD')
    url = 'https://example.invalid/repo'
    monkeypatch.delenv('AMPLIFIER_SOURCE_STORE', raising=False)
    monkeypatch.setenv('AMPLIFIER_WEB_HOME', str(home))
    monkeypatch.setenv('PYTHONDONTWRITEBYTECODE', '0')
    store = shared.SharedSourceStore(home / 'source-store')
    await store.ensure(url, revision, existing=source)
    obj = store.checkout(url, revision)
    environment = {**os.environ, **store_environment(home)}
    environment.pop('PYTHONPYCACHEPREFIX', None)
    from amplifier_web.host.config import worker_environment
    assert worker_environment()['PYTHONDONTWRITEBYTECODE'] == '1'
    for _ in range(2):
        subprocess.run([sys.executable, '-c', 'import fixture_module; assert fixture_module.value == 42'],
                       cwd=obj, env=environment, check=True)
        assert store.verify(url, revision) == obj
        assert not list(obj.rglob('*.pyc'))
    # The fix must not relax detection of either generated or edited code.
    environment.pop('PYTHONDONTWRITEBYTECODE')
    # Store objects are read-only. Deliberately permit this tampering control
    # for an ordinary CI user as well as root; import policy alone is tested above.
    obj.chmod(obj.stat().st_mode | 0o200)
    subprocess.run([sys.executable, '-c', 'import fixture_module'], cwd=obj, env=environment, check=True)
    assert list(obj.rglob('*.pyc'))
    # Restore publication's seal so verification reaches the dirty-content
    # guard rather than stopping at the deliberately writable fixture root.
    obj.chmod(obj.stat().st_mode & ~0o222)
    with pytest.raises(ValueError, match='contents changed'):
        store.verify(url, revision)
