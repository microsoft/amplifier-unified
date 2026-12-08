"""Unknown WSL inventory must never authorize cleanup of a guessed distro."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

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


@pytest.fixture
def hosted_owner(monkeypatch):
    monkeypatch.setattr(fixture.sys, "platform", "win32")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("AMPLIFIER_CONSUMER_WSL_TRIAL", "hosted-disposable")
    monkeypatch.setattr(fixture.subprocess, "run", lambda *args, **kwargs: pytest.fail("No WSL operation"))


@pytest.mark.parametrize("fault", ["baseline", "candidate", "startup", "api", "legacy-version", "legacy-revision"])
def test_upgrade_closure_options_refuse_before_artifact_or_distro_effect(tmp_path, monkeypatch, hosted_owner, fault):
    options = {"host_artifact": tmp_path / "candidate", "baseline_artifact": tmp_path / "baseline",
               "upgrade_closure_only": True}
    if fault == "baseline": options["baseline_artifact"] = None
    elif fault == "candidate": options["host_artifact"] = None
    elif fault == "startup": options["startup_lifecycle"] = True
    elif fault == "api": options["api_connection"] = tmp_path / "private-connection.json"
    elif fault == "legacy-version": options["legacy_version"] = "0.137.7"
    else: options["legacy_revision"] = "a" * 40
    def forbidden(*args, **kwargs):
        pytest.fail("No artifact admission or scratch creation with conflicting options")
    monkeypatch.setitem(sys.modules, "consumer_wsl_update", SimpleNamespace(
        payload=forbidden, baseline=forbidden, declared_configuration=forbidden))
    monkeypatch.setattr(fixture.tempfile, "mkdtemp", forbidden)
    output = tmp_path / "not-created"
    with pytest.raises(ValueError, match="Upgrade closure only requires"):
        fixture.main(output, **options)
    assert not output.exists()


@pytest.mark.parametrize("fault", ["candidate", "baseline", "missing-declaration", "changed-declaration"])
def test_upgrade_closure_validates_originals_then_declaration_before_output(tmp_path, monkeypatch, hosted_owner, fault):
    output, candidate_path, baseline_path = (tmp_path / name for name in ("not-created", "candidate", "baseline"))
    candidate = {"revision": "a" * 40}
    calls = []
    def payload(path):
        assert path == candidate_path and not output.exists()
        calls.append("candidate")
        if fault == "candidate": raise ValueError("Synthetic candidate refusal")
        return candidate
    def baseline(path, selected):
        assert path == baseline_path and selected is candidate and not output.exists()
        calls.append("baseline")
        if fault == "baseline": raise ValueError("Synthetic baseline refusal")
    def declaration(path, selected):
        assert path == candidate_path and selected is candidate and not output.exists()
        calls.append("declaration")
        if fault == "changed-declaration": raise ValueError("Synthetic declaration refusal")
        return None
    monkeypatch.setitem(sys.modules, "consumer_wsl_update", SimpleNamespace(
        payload=payload, baseline=baseline, declared_configuration=declaration))
    monkeypatch.setattr(fixture.tempfile, "mkdtemp", lambda **kwargs: pytest.fail("No scratch before admission"))
    with pytest.raises(ValueError, match="refusal|requires the exact producer configuration"):
        fixture.main(output, host_artifact=candidate_path, baseline_artifact=baseline_path,
                     upgrade_closure_only=True)
    assert calls == (["candidate"] if fault == "candidate" else
                     ["candidate", "baseline"] if fault == "baseline" else
                     ["candidate", "baseline", "declaration"])
    assert not output.exists()


@pytest.mark.parametrize("narrow", [False, True])
def test_boot_reaches_scratch_only_after_selected_mode_admission(tmp_path, monkeypatch, hosted_owner, narrow):
    output, candidate_path, baseline_path = (tmp_path / name for name in ("evidence", "candidate", "baseline"))
    candidate = {"revision": "a" * 40}
    calls = []
    def payload(path):
        assert path == candidate_path and not output.exists()
        calls.append("candidate")
        return candidate
    def baseline(path, selected):
        assert path == baseline_path and selected is candidate and not output.exists()
        calls.append("baseline")
    def declaration(path, selected):
        assert narrow and path == candidate_path and selected is candidate and not output.exists()
        calls.append("declaration")
        return {"path": candidate_path / "runtime-configuration.json", "sha256": "b" * 64}
    monkeypatch.setitem(sys.modules, "consumer_wsl_update", SimpleNamespace(
        payload=payload, baseline=baseline, declared_configuration=declaration))
    def admitted_scratch(**kwargs):
        assert calls == ["candidate", "baseline", *(["declaration"] if narrow else [])]
        assert output.is_dir() and not list(output.iterdir())
        raise RuntimeError("Stop the test at the admitted scratch boundary")
    monkeypatch.setattr(fixture.tempfile, "mkdtemp", admitted_scratch)
    with pytest.raises(RuntimeError, match="admitted scratch boundary"):
        fixture.main(output, host_artifact=candidate_path, baseline_artifact=baseline_path,
                     upgrade_closure_only=narrow)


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
