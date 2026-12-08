"""Real-model opt-in never exposes its key or mutates an unowned guest."""
import hashlib
import importlib.util
import json
import os
from contextlib import contextmanager
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

spec = importlib.util.spec_from_file_location("consumer_wsl_workflow",
    Path(__file__).parent / "fixtures/consumer_wsl_workflow.py")
fixture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fixture)
helper_spec = importlib.util.spec_from_file_location("manual_app_handoff_native",
    Path(__file__).parent / "fixtures/manual_app_handoff_native.py")
native_helper = importlib.util.module_from_spec(helper_spec)
helper_spec.loader.exec_module(native_helper)


@pytest.fixture
def hosted(tmp_path, monkeypatch):
    monkeypatch.setattr(fixture.sys, "platform", "win32")
    for key, value in {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted",
                      "AMPLIFIER_CONSUMER_WSL_TRIAL": "hosted-disposable", "GITHUB_RUN_ID": "1234",
                      "GITHUB_RUN_ATTEMPT": "1", "RUNNER_TEMP": str(tmp_path / "runner-temp"),
                      "TEMP": str(tmp_path)}.items():
        monkeypatch.setenv(key, value)
    ownership = SimpleNamespace(current="Administrators", entries=0)
    @contextmanager
    def account_owner():
        original = ownership.current
        ownership.current = "TokenUser"
        ownership.entries += 1
        try:
            yield
        finally:
            ownership.current = original
    monkeypatch.setattr(native_helper, "token_user_default_owner", account_owner)
    monkeypatch.setitem(sys.modules, "manual_app_handoff_native", native_helper)
    args = SimpleNamespace(live_api=True, host_artifact=tmp_path / "artifact", output=tmp_path / "evidence",
        legacy_version="0.137.7", legacy_revision="a" * 40, startup_lifecycle=False, baseline_artifact=None,
        upgrade_closure_only=False, ownership=ownership)
    return args


@pytest.mark.parametrize("fault", ["missing-key", "missing-revision", "wrong-owner"])
def test_live_requirements_fail_before_private_file_or_guest_effect(hosted, monkeypatch, fault):
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "synthetic-never-sent")
    if fault == "missing-key":
        monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY")
    elif fault == "missing-revision":
        hosted.legacy_revision = None
    else:
        monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    monkeypatch.setattr(fixture, "native", lambda: pytest.fail("No private file effect allowed"))
    with pytest.raises((ValueError, RuntimeError)):
        fixture.run(hosted)
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ
    assert not list(hosted.output.parent.iterdir())
    assert hosted.ownership.entries == 0


def fake_native(ownership, *, failure=None):
    @contextmanager
    def directory(folder, *, owned_root, create=False):
        assert owned_root == folder
        if create:
            assert ownership.current == "TokenUser"
            if failure == "directory":
                raise PermissionError("Synthetic private directory refusal")
            folder.mkdir(mode=0o700)
        def publish(name, content):
            assert ownership.current == "TokenUser"
            if failure == name:
                raise PermissionError("Synthetic private publication refusal")
            with (folder / name).open("xb") as stream:
                stream.write(content)
        def remove(name, expected):
            assert ownership.current == "Administrators"
            path = folder / name
            if hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                raise ValueError("Changed private file")
            path.unlink()
        yield SimpleNamespace(publish_private=publish, remove_private=remove,
                              read_private=lambda name, limit: (folder / name).read_bytes())
    return SimpleNamespace(directory=directory, current_process_sid=lambda: "S-1-owned-test-account")


def test_private_key_does_not_reach_guest_environment_and_is_removed_on_failure(hosted, monkeypatch):
    key = "synthetic-private-key-never-sent"
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", key)
    monkeypatch.setattr(fixture, "native", lambda: fake_native(hosted.ownership))
    def guest(output, artifact, startup, legacy, connection, revision, baseline, *, upgrade_closure_only):
        assert upgrade_closure_only is False
        assert hosted.ownership.current == "Administrators"
        assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ
        assert not connection.is_relative_to(output)
        value = json.loads(connection.read_bytes())
        assert value == {"apiKey": key, "baseUrl": "https://api.openai.com/v1", "model": "gpt-6.2-sol"}
        assert revision == hosted.legacy_revision
        raise RuntimeError("Synthetic guest failure")
    monkeypatch.setitem(sys.modules, "consumer_wsl_boot", SimpleNamespace(main=guest))
    with pytest.raises(RuntimeError, match="Synthetic guest failure"):
        fixture.run(hosted)
    assert not fixture.owner()[0].exists()
    assert hosted.ownership.current == "Administrators" and hosted.ownership.entries == 1
    fixture.cleanup()  # The always-run workflow cleanup is idempotent afterward.


def test_private_creation_uses_account_temp_and_restores_owner_before_guest(hosted, monkeypatch):
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "synthetic-never-sent")
    monkeypatch.setattr(fixture, "native", lambda: fake_native(hosted.ownership))
    runner_temp = Path(os.environ["RUNNER_TEMP"])
    runner_temp.mkdir()
    marker = runner_temp / "keep.txt"
    marker.write_bytes(b"Existing runner state must not be repaired or used for the key")
    before = marker.read_bytes()
    def guest(output, artifact, startup, legacy, connection, revision, baseline, *, upgrade_closure_only):
        assert upgrade_closure_only is False
        assert hosted.ownership.current == "Administrators"
        assert connection.parent.parent == Path(os.environ["TEMP"])
        assert not connection.is_relative_to(runner_temp)
        assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ
        return 0
    monkeypatch.setitem(sys.modules, "consumer_wsl_boot", SimpleNamespace(main=guest))
    assert fixture.run(hosted) == 0
    assert not fixture.owner()[0].exists()
    assert marker.read_bytes() == before and list(runner_temp.iterdir()) == [marker]
    assert hosted.ownership.current == "Administrators" and hosted.ownership.entries == 1


@pytest.mark.parametrize("failure", ["directory", "connection.json"])
def test_private_creation_failure_restores_owner_and_never_starts_guest(hosted, monkeypatch, failure):
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "synthetic-never-sent")
    monkeypatch.setattr(fixture, "native", lambda: fake_native(hosted.ownership, failure=failure))
    monkeypatch.setitem(sys.modules, "consumer_wsl_boot",
                        SimpleNamespace(main=lambda *args: pytest.fail("No guest after private refusal")))
    with pytest.raises(PermissionError, match="Synthetic private"):
        fixture.run(hosted)
    assert hosted.ownership.current == "Administrators" and hosted.ownership.entries == 1
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ
    assert not fixture.owner()[0].exists()


def test_unsafe_account_temp_never_falls_back_to_runner_temp(hosted, monkeypatch):
    alias = hosted.output.parent / "alias"
    alias.symlink_to(hosted.output.parent, target_is_directory=True)
    monkeypatch.setenv("TEMP", str(alias))
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "synthetic-never-sent")
    monkeypatch.setattr(fixture, "native", lambda: pytest.fail("No private creation below an alias"))
    with pytest.raises(AssertionError):
        fixture.run(hosted)
    assert hosted.ownership.entries == 0
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ


def test_false_opt_in_never_provisions_or_sends_configured_key(hosted, monkeypatch):
    hosted.live_api = False
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "synthetic-never-sent")
    monkeypatch.setattr(fixture, "native", lambda: pytest.fail("No key file without opt-in"))
    def guest(*args, upgrade_closure_only):
        assert upgrade_closure_only is False
        assert args[4] is None
        assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ
        return 0
    monkeypatch.setitem(sys.modules, "consumer_wsl_boot", SimpleNamespace(main=guest))
    assert fixture.run(hosted) == 0


@pytest.mark.parametrize("conflict", ["live_api", "startup_lifecycle", "legacy_version", "legacy_revision"])
def test_upgrade_closure_conflicts_refuse_before_private_file_or_guest(hosted, monkeypatch, conflict):
    hosted.upgrade_closure_only = True
    hosted.live_api = hosted.startup_lifecycle = False
    hosted.legacy_version = hosted.legacy_revision = None
    setattr(hosted, conflict, "0.137.7" if conflict == "legacy_version" else
            "a" * 40 if conflict == "legacy_revision" else True)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "synthetic-never-sent")
    monkeypatch.setattr(fixture, "native", lambda: pytest.fail("No private file for the narrow qualification"))
    monkeypatch.setitem(sys.modules, "consumer_wsl_boot",
                        SimpleNamespace(main=lambda *args, **kwargs: pytest.fail("No guest with conflicting cases")))
    with pytest.raises(ValueError, match="Upgrade closure qualification excludes"):
        fixture.run(hosted)
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ
    assert hosted.ownership.entries == 0
    assert not list(hosted.output.parent.iterdir())


def test_upgrade_closure_forwards_exact_inputs_without_private_connection(hosted, monkeypatch):
    hosted.upgrade_closure_only = True
    hosted.live_api = False
    hosted.legacy_version = hosted.legacy_revision = None
    hosted.baseline_artifact = hosted.output.parent / "baseline"
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "synthetic-never-sent")
    monkeypatch.setattr(fixture, "native", lambda: pytest.fail("No key file for the narrow qualification"))
    calls = []
    def guest(output, artifact, startup, legacy, connection, revision, baseline, *, upgrade_closure_only):
        assert (output, artifact, baseline) == (hosted.output, hosted.host_artifact, hosted.baseline_artifact)
        assert upgrade_closure_only is True
        assert not startup and legacy is None and revision is None and connection is None
        assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ
        calls.append("exact upgrade closure")
        return 0
    monkeypatch.setitem(sys.modules, "consumer_wsl_boot", SimpleNamespace(main=guest))
    assert fixture.run(hosted) == 0
    assert calls == ["exact upgrade closure"] and hosted.ownership.entries == 0
    assert not list(hosted.output.parent.iterdir())


def test_workflow_installs_declaration_reader_prerequisite_before_trials():
    import yaml
    path = Path(__file__).parents[1] / ".github/workflows/consumer-wsl-acceptance.yml"
    steps = yaml.load(path.read_text(), Loader=yaml.BaseLoader)["jobs"]["wsl"]["steps"]
    setup = next(i for i, step in enumerate(steps) if "actions/setup-python@" in step.get("uses", ""))
    prerequisite = next(i for i, step in enumerate(steps)
                        if step.get("run") == "python -m pip install 'packaging==25.0'")
    baseline = next(i for i, step in enumerate(steps) if "consumer_wsl_update.py" in step.get("run", ""))
    trial = next(i for i, step in enumerate(steps) if "--output" in step.get("run", "")
                 and "consumer_wsl_workflow.py" in step["run"])
    assert setup < prerequisite < baseline < trial
    assert "if" not in steps[prerequisite] and "env" not in steps[prerequisite]


def test_workflow_secret_is_step_only_and_default_opt_in_is_false():
    import yaml
    path = Path(__file__).parents[1] / ".github/workflows/consumer-wsl-acceptance.yml"
    value = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    assert value["on"]["workflow_dispatch"]["inputs"]["live_api"]["default"] == "false"
    inputs = value["on"]["workflow_dispatch"]["inputs"]
    assert inputs["upgrade_closure_only"]["default"] == "false"
    assert inputs["legacy_version"]["default"] == "0.137.7"
    assert "env" not in value and "env" not in value["jobs"]["wsl"]
    steps = value["jobs"]["wsl"]["steps"]
    secret = [step for step in steps if "CONSUMER_QUALIFICATION_OPENAI_API_KEY" in step.get("env", {})]
    assert len(secret) == 1 and "--live-api" in secret[0]["run"]
    assert secret[0]["env"]["UPGRADE_CLOSURE_ONLY"] == "${{ inputs.upgrade_closure_only }}"
    assert "if ($env:UPGRADE_CLOSURE_ONLY -eq 'true') { $extra += @('--upgrade-closure-only') }" in secret[0]["run"]
    legacy_forwarding = next(line for line in secret[0]["run"].splitlines() if "@('--legacy-version'" in line)
    assert "$env:UPGRADE_CLOSURE_ONLY -ne 'true'" in legacy_forwarding
    assert any(step.get("if") == "always()" and "--cleanup" in step.get("run", "") for step in steps)
    upload = next(step for step in steps if "actions/upload-artifact@" in step.get("uses", ""))
    assert "consumer-wsl-private" not in upload["with"]["path"]
