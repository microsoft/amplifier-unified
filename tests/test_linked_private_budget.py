"""The Windows ledger uses its existing private-file capacity before publication."""
from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest

from amplifier_web import linked_instances, windows_files
from amplifier_web.errors import AppError


def test_windows_ledger_read_uses_supported_private_bound(tmp_path, monkeypatch):
    monkeypatch.setattr(linked_instances, 'os', SimpleNamespace(name='nt'))
    @contextmanager
    def directory(path, **kwargs):
        assert kwargs == {'owned_root': tmp_path, 'create': False}
        class Pinned:
            def read_private(self, name, *, limit):
                assert name == 'v1.json' and limit == 1024 * 1024
                raise FileNotFoundError(name)
        yield Pinned()
    monkeypatch.setattr(windows_files, 'directory', directory)
    with pytest.raises(FileNotFoundError):
        linked_instances.LinkStore(tmp_path)._read()


def test_platform_budget_matches_storage_without_reducing_posix(monkeypatch):
    monkeypatch.setattr(linked_instances, 'os', SimpleNamespace(name='posix'))
    assert linked_instances.state_limit() == 2 * 1024 * 1024
    monkeypatch.setattr(linked_instances, 'os', SimpleNamespace(name='nt'))
    assert linked_instances.state_limit() == 1024 * 1024


def test_windows_ledger_refuses_over_capacity_before_any_publish(tmp_path, monkeypatch):
    monkeypatch.setattr(linked_instances, 'os', SimpleNamespace(name='nt'))
    original = json.dumps({'version': 1, 'instanceId': 'a' * 32, 'commands': {}, 'links': {}}).encode()
    @contextmanager
    def directory(path, **kwargs):
        if kwargs.get('create'):
            path.mkdir(parents=True, exist_ok=True)
        yield SimpleNamespace(read_private=lambda *a, **kw: original)
    monkeypatch.setattr(windows_files, 'directory', directory)
    monkeypatch.setattr(linked_instances, 'write_private', lambda *a, **kw: pytest.fail('Capacity failure must preserve the old ledger'))
    with pytest.raises(AppError, match='receipt limit'):
        with linked_instances.LinkStore(tmp_path).transaction() as state:
            state['commands']['new'] = 'x' * (1024 * 1024)
