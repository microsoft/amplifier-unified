"""Unknown WSL inventory must never authorize cleanup of a guessed distro."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess

import pytest

spec = importlib.util.spec_from_file_location("consumer_wsl_boot", Path(__file__).parent / "fixtures/consumer_wsl_boot.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)


@pytest.mark.parametrize('github,runner,opt_in', [
    ('false', 'github-hosted', 'hosted-disposable'),
    ('true', 'self-hosted', 'hosted-disposable'),
    ('true', 'github-hosted', ''),
])
def test_fixture_requires_explicit_hosted_owner_before_any_effect(tmp_path, monkeypatch, github, runner, opt_in):
    monkeypatch.setattr(fixture.sys, 'platform', 'win32')
    monkeypatch.setenv('GITHUB_ACTIONS', github)
    monkeypatch.setenv('RUNNER_ENVIRONMENT', runner)
    monkeypatch.setenv('AMPLIFIER_CONSUMER_WSL_TRIAL', opt_in)
    monkeypatch.setattr(fixture.subprocess, 'run', lambda *args, **kwargs: pytest.fail('No WSL operation allowed'))
    output = tmp_path / 'not-created'
    with pytest.raises(RuntimeError, match='explicitly opted-in'):
        fixture.main(output)
    assert not output.exists()


def test_empty_inventory_has_known_wsl_exit_and_message():
    result = subprocess.CompletedProcess([], -1,
        "Windows Subsystem for Linux has no installed distributions.\r\n".encode("utf-16-le"), b"")
    assert fixture.registered_names(result) == set()


def test_failed_inventory_is_unknown_not_empty():
    result = subprocess.CompletedProcess([], -1, b"", b"The WSL service is unavailable")
    with pytest.raises(RuntimeError, match="Cannot establish"):
        fixture.registered_names(result)


def test_utf16_inventory_retains_every_existing_name():
    result = subprocess.CompletedProcess([], 0,
        "Existing Ubuntu\r\nAmplifierQualification-other\r\n".encode("utf-16"), b"")
    assert fixture.registered_names(result) == {"Existing Ubuntu", "AmplifierQualification-other"}
