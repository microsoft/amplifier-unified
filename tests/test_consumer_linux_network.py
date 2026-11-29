"""Ordinary-user qualification retains the distinct, loopback-only boundary."""
import json
from pathlib import Path
import runpy

import pytest

prove = runpy.run_path(str(Path(__file__).parent / 'fixtures/consumer_linux_network.py'))['prove']


def test_captured_parent_identity_works_without_permission_to_read_root():
    def readlink(path):
        if path == '/proc/1/ns/net':
            raise PermissionError(path)
        return 'net:[200]'
    assert prove('net:[100]', readlink=readlink,
                 output=lambda *a, **kw: '[{"ifname":"lo"}]') == 'linux-loopback-network-namespace'


@pytest.mark.parametrize('parent,interfaces', [
    ('net:[200]', ['lo']), ('unobserved', ['lo']),
    ('net:[100]', ['lo', 'eth0']), ('net:[100]', []),
])
def test_invalid_isolation_is_rejected(parent, interfaces):
    with pytest.raises(RuntimeError):
        prove(parent, readlink=lambda _: 'net:[200]',
              output=lambda *a, **kw: json.dumps([{'ifname': name} for name in interfaces]))


def test_no_captured_identity_does_not_hide_failed_root_observation():
    def denied(path):
        raise PermissionError(path)
    with pytest.raises(PermissionError):
        prove(readlink=denied)
