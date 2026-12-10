"""Only read old UV settlement targets; routine updates never create them."""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from amplifier_web import app_updates, application_generations as generations
from amplifier_web import deployment_service as services


@pytest.mark.parametrize('changed', [None, 'prefix', 'digest', 'pointer', 'unmanaged'])
async def test_historical_uv_settlement_needs_exact_stable_successor(tmp_path, monkeypatch, changed):
    stable = tmp_path / 'stable'
    metadata = stable / 'lib/python3.13/site-packages/amplifier_unified-1.0.0.dist-info/METADATA'
    metadata.parent.mkdir(parents=True)
    metadata.write_text('Name: amplifier-unified\nVersion: 1.0.0\n')
    target = {'stableInstallation': generations.bootstrap_identity(stable)}
    manager = SimpleNamespace(home=tmp_path / 'app')
    monkeypatch.setattr(app_updates, 'sys', SimpleNamespace(platform='linux', prefix=str(stable)))
    monkeypatch.setattr(app_updates, '__file__', str(stable / 'lib/amplifier_web/app_updates.py'))
    monkeypatch.setattr(services, 'current_process_is_unit_managed', lambda home: changed != 'unmanaged')
    monkeypatch.setattr(generations, 'binding_bytes', lambda home: b'old-selected-generation' if changed == 'pointer' else None)
    monkeypatch.setattr(app_updates, 'installed_target', AsyncMock(return_value=(
        '/fixture/uv', '/fixture/launcher', stable / 'bin/python', {'installation': str(stable)})))
    if changed == 'prefix':
        app_updates.sys.prefix = str(tmp_path / 'candidate')
    elif changed == 'digest':
        metadata.write_text('Name: amplifier-unified\nVersion: 2.0.0\n')
    assert await app_updates.verify_uv_settlement(manager, target) is (changed is None)
    assert await app_updates.verify_uv_settlement(manager, {})
