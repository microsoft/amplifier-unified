"""Admission, provenance and no-replay contracts of actual hosted Inno tests."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("inno_native_case", ROOT / "tests/fixtures/consumer_inno_native.py")
case = importlib.util.module_from_spec(spec)
spec.loader.exec_module(case)


@pytest.mark.parametrize("target", ["windows-x86_64", "windows-aarch64"])
def test_both_native_targets_require_exact_public_selection(target):
    selection = {"target": target, "version": "0.142.0", "revision": "a" * 40}
    assert case.selected(selection) == selection


@pytest.mark.parametrize("change", [{"target": "linux-aarch64"}, {"revision": "main"}, {"version": "latest"}])
def test_inexact_selection_is_refused_before_account_creation(change):
    with pytest.raises(ValueError):
        case.selected({"target": "windows-aarch64", "version": "0.142.0", "revision": "a" * 40, **change})


def test_failure_retains_location_without_arbitrary_private_message():
    try:
        raise ValueError("private secret and provider response")
    except ValueError as error:
        value = case.failure(error)
    assert value["errorType"] == "ValueError"
    assert value["frames"][-1]["function"] == "test_failure_retains_location_without_arbitrary_private_message"
    assert "secret" not in json.dumps(value) and "provider response" not in json.dumps(value)


def test_uncertain_action_has_one_saved_id_and_is_never_replayed(tmp_path, monkeypatch):
    calls = []
    def request(*args):
        calls.append(args)
        raise TimeoutError("Response lost after admission")
    host = SimpleNamespace(command=lambda identity: (False, None), http=request)
    ledger, path = {"case": "owned", "actions": {}}, tmp_path / "ledger.json"
    monkeypatch.setattr(case, "healthy", lambda *args: None)
    with pytest.raises(TimeoutError):
        case.post(host, {}, ledger, path, "provider", "providers.save", {"apiKey": "test-secret"})
    reopened = json.loads(path.read_text())
    with pytest.raises(AssertionError, match="cannot be replayed"):
        case.post(host, {}, reopened, path, "provider", "providers.save", {"apiKey": "test-secret"})
    assert len(calls) == 1
    assert "test-secret" not in path.read_text() and "apiKey" not in path.read_text()


def test_received_action_is_observed_without_duplicate_post(tmp_path):
    receipt = {"accepted": True, "sessionId": "owned"}
    host = SimpleNamespace(command=lambda identity: (True, receipt), http=lambda *args: pytest.fail("replayed"))
    assert case.post(host, {}, {"case": "owned", "actions": {}}, tmp_path / "ledger", "create", "session.create", {}) == receipt


def test_missing_receipt_never_counts_as_success(tmp_path):
    host = SimpleNamespace(command=lambda identity: (True, None), http=lambda *args: pytest.fail("replayed"))
    with pytest.raises(RuntimeError, match="no accepted receipt"):
        case.post(host, {}, {"case": "owned", "actions": {}}, tmp_path / "ledger", "create", "session.create", {})


def test_windows_identity_read_uses_existing_private_owner(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    events = []
    @contextmanager
    def directory(path, *, owned_root, create):
        events.append((path, owned_root, create))
        yield SimpleNamespace(read_private=lambda name, *, limit: (name, limit))
    monkeypatch.setattr(windows_files, "directory", directory)
    # Replace only the helper's os reference, never os.name process-wide.
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    value = case.api.read(tmp_path / "control-token", secret=True)
    assert value == ("control-token", 1024 * 1024)
    assert events == [(tmp_path, tmp_path, False)]


def test_identity_reader_obeys_the_real_windows_private_read_limit(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    # Use the actual owner's read_private argument check, then replace only
    # native handle operations. A permissive fake would miss the observed bug.
    owned = object.__new__(windows_files.PinnedDirectory)
    events = []
    owned._check = lambda: events.append("pinned")
    owned._existing = lambda name: 73
    owned._api = SimpleNamespace(read=lambda handle, *, limit: b"private bytes", close=events.append)
    @contextmanager
    def directory(*args, **kwargs):
        yield owned
    monkeypatch.setattr(windows_files, "directory", directory)
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    with pytest.raises(ValueError, match="1 MiB"):
        owned.read_private("leaf.crt", limit=case.api.LIMIT)
    assert case.api.read(tmp_path / "leaf.crt") == b"private bytes"
    assert events == ["pinned", 73]


def test_windows_private_refusal_is_not_a_plain_file_read_fallback(tmp_path, monkeypatch):
    from amplifier_web import windows_files
    @contextmanager
    def refused(*args, **kwargs):
        raise PermissionError("not private")
        yield
    monkeypatch.setattr(windows_files, "directory", refused)
    monkeypatch.setattr(case.api, "os", SimpleNamespace(name="nt"))
    path = tmp_path / "control-token"
    path.write_text("must-not-be-read")
    with pytest.raises(PermissionError):
        case.api.read(path, secret=True)


def test_actual_inno_has_no_source_install_substitute(tmp_path, monkeypatch):
    root, installer = tmp_path / "Amplifier", tmp_path / "original.exe"
    installer.write_bytes(b"original fixture bytes")
    calls = []
    monkeypatch.setattr(case.account, "installation_folder", lambda: root)
    def run(command, **kwargs):
        calls.append((command, kwargs))
        (root / "host/python").mkdir(parents=True)
        (root / "host/python/python.exe").write_bytes(b"native Python")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(case.subprocess, "run", run)
    value = case.install(tmp_path, tmp_path, "fresh", {"installer": str(installer), "installerSha256": case.sha(installer)})
    assert value["ok"]
    assert calls[0][0] == [str(installer), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOOPEN", "/NOSTART"]
    assert len(calls) == 1 and calls[0][1]["timeout"] == 1200


def test_changed_executable_cannot_run(tmp_path, monkeypatch):
    installer = tmp_path / "original.exe"
    installer.write_bytes(b"changed")
    monkeypatch.setattr(case.account, "installation_folder", lambda: tmp_path / "not-installed")
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: pytest.fail("changed executable ran"))
    with pytest.raises(AssertionError, match="installer changed"):
        case.install(tmp_path, tmp_path, "fresh", {"installer": str(installer), "installerSha256": "0" * 64})


@pytest.mark.parametrize("target", ["windows-x86_64", "windows-aarch64"])
@pytest.mark.parametrize("changed", [None, "bytes", "target", "version", "source", "bootstrap"])
def test_prepare_reuses_each_exact_original_without_a_compiler(tmp_path, monkeypatch, target, changed):
    original = tmp_path / "original/online-bootstrap"
    original.mkdir(parents=True)
    bootstrap = original / "amplifier-unified-bootstrap.pyz"
    bootstrap.write_bytes(b"original shared bootstrap")
    binding = case.INSTALLERS[target]
    installer = original / f"AmplifierSetup-{binding['version']}-{target}.exe"
    installer.write_bytes(b"original " + target.encode())
    expected = case.sha(installer)
    monkeypatch.setitem(case.INSTALLERS, target, {**binding, "bootstrapSha256": case.sha(bootstrap), "sha256": expected})
    compiled = {"kind": "windows-inno-online-bootstrap", "version": binding["version"],
                "target": target, "source": binding["source"], "compiled": True,
                "nativeInstallQualified": False, "bootstrapSha256": case.sha(bootstrap),
                "sha256": expected, "file": "original Windows producer path"}
    if changed == "bytes":
        installer.write_bytes(b"changed")
    elif changed == "target":
        compiled["target"] = "windows-aarch64" if target == "windows-x86_64" else "windows-x86_64"
    elif changed in {"version", "source"}:
        compiled[changed] = "0.141.3" if changed == "version" else "a" * 40
    elif changed == "bootstrap":
        bootstrap.write_bytes(b"different bootstrap")
    (original / (target + "-receipt.json")).write_text(json.dumps(compiled))
    stage, exchange, evidence = tmp_path / "stage", tmp_path / "exchange", tmp_path / "evidence"
    monkeypatch.setattr(case.account, "folders", lambda: (stage, exchange))
    monkeypatch.setattr(case.account, "evidence", lambda: evidence)
    saved = {}
    monkeypatch.setattr(case.account, "save", lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, "execute", lambda *args, **kwargs: pytest.fail("Inline compilation is forbidden"))
    monkeypatch.setattr(case.subprocess, "check_output", lambda *args, **kwargs: "b" * 40)
    args = SimpleNamespace(target=target, version="0.142.0", revision="a" * 40,
                           original=original.parent)
    if changed:
        with pytest.raises(AssertionError, match="original"):
            case.prepare(args)
        assert not saved and not evidence.exists()
    else:
        assert case.prepare(args)
        assert (stage / installer.name).read_bytes() == (evidence / installer.name).read_bytes() == installer.read_bytes()
        assert saved["prepared.json"]["installerSha256"] == expected
        assert saved["prepared.json"]["target"] == target
        assert saved["inno-compiled.json"]["source"] == binding["source"]
        assert saved["prepared.json"]["bootstrapSource"] == binding["source"]


def test_online_lane_binds_retained_arm_and_x64_originals_without_compilation():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["online-installer"]
    assert job["env"]["ORIGINAL_RUN"] == "${{ inputs.target == 'windows-aarch64' && '46911874537' || '46871138583' }}"
    assert job["env"]["ORIGINAL_ARTIFACT"] == "${{ inputs.target == 'windows-aarch64' && '15619797487' || '15596809816' }}"
    assert "eb38501c535f348c225915689c6b45e4faef313a" in job["env"]["ORIGINAL_SOURCE"]
    assert "a81cf6fb0dbb76caafac45d01bf23ec74ff87cf7ebe216908e604371c8b0dd18" in job["env"]["ORIGINAL_DIGEST"]
    download = next(step for step in job["steps"] if "download-artifact" in step.get("uses", ""))
    assert download["with"]["artifact-ids"] == "${{ env.ORIGINAL_ARTIFACT }}"
    assert download["with"]["run-id"] == "${{ env.ORIGINAL_RUN }}"
    assert download["with"]["merge-multiple"] == "true"
    text = json.dumps(job)
    assert "package_consumer_inno" not in text and "--compiler" not in text and ".bootstrap-owner" not in text
    assert case.INSTALLERS == {
        "windows-x86_64": {
            "version": "0.141.4",
            "source": "9b751f3a7d313a46971b96be9416c56c9e4f6476",
            "bootstrapSha256": "a9fe9c81f4971a6040716f66a8780b20c13958fb01e740082aae805caa22acf4",
            "sha256": "3a53e2c9d622a9483fce092f058c8d5082ba73b702b86033c9a72bb5ac09988d",
        },
        "windows-aarch64": {
            "version": "0.141.15",
            "source": "d60f622bfc4798ad54fb14770933ccf0f2736038",
            "bootstrapSha256": "ec44082cc22bc38a60c6065d3eefc90aa27e6583ad14e96d9d41c988b3e2c4a7",
            "sha256": "c4d119c5741146bdd884df862eed22fd94cae791e2bab85124675b509715b0b4",
        },
    }


def test_emulated_x64_python_cannot_qualify_an_arm_model_journey(monkeypatch):
    monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-amd64")
    monkeypatch.setattr(case, "bound_host", lambda *args: pytest.fail("A nonnative host must not be touched"))
    with pytest.raises(AssertionError, match="native to the selected Windows target"):
        case.model(None, None, "seed", {"target": "windows-aarch64"}, None)


def test_online_lane_is_opt_in_and_only_one_step_receives_model_key():
    workflow = yaml.load((ROOT / ".github/workflows/windows-standard-account.yml").read_text(), Loader=yaml.BaseLoader)
    job = workflow["jobs"]["online-installer"]
    assert job["if"] == "${{ github.event_name == 'workflow_dispatch' && (inputs.online_installer || inputs.account_only) }}"
    assert job["runs-on"] == "${{ inputs.target == 'windows-aarch64' && 'windows-11-arm' || 'windows-2025' }}"
    assert job["env"][case.account.OPT_IN] == "1"
    keys = [(index, step) for index, step in enumerate(job["steps"])
            if "CONSUMER_QUALIFICATION_OPENAI_API_KEY" in step.get("env", {})]
    assert len(keys) == 1
    index, step = keys[0]
    assert step["if"] == "${{ !inputs.account_only }}"
    assert step["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run"
    diagnostic, cleanup, upload = job["steps"][index + 1:]
    assert diagnostic["if"] == "${{ inputs.account_only }}" and not diagnostic.get("env")
    assert diagnostic["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run --account-only"
    assert cleanup["if"] == upload["if"] == "always()"
    assert not cleanup.get("env") and not upload.get("env")
    assert upload["with"]["path"] == "${{ runner.temp }}/standard-account-evidence/"
    assert all("continue-on-error" not in step for step in job["steps"])


@pytest.mark.parametrize("sign_in_succeeds", [True, False])
def test_account_only_never_delivers_a_key_or_runs_an_installer_phase(tmp_path, monkeypatch, sign_in_succeeds):
    prepared = {"target": "windows-aarch64", "version": "0.141.17", "revision": "a" * 40,
                "stage": str(tmp_path / "stage"), "exchange": str(tmp_path / "exchange")}
    files, signed_out = {"prepared.json": prepared}, []
    monkeypatch.delenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(case.account, "saved", files.get)
    monkeypatch.setattr(case.account, "save", lambda name, value: files.__setitem__(name, value))
    monkeypatch.setattr(case.account, "sign_in_environment", lambda: {"productType": 1})
    def create(value, report):
        files["ownership.json"] = {"user": "owned-user"}
        report["stage"] = "the first sign-in"
        if not sign_in_succeeds:
            raise RuntimeError("private discarded error")
        return "owned-user", "private-password", "owned-sid", "owned-viewer", 7
    monkeypatch.setattr(case.account, "create_signed_in_account", create)
    monkeypatch.setattr(case.account, "in_session", lambda *args, **kwargs: pytest.fail("An installer/model phase started"))
    monkeypatch.setattr(case.account, "sign_out", lambda *args: signed_out.append(args) or True)
    assert case.run(account_only=True) is sign_in_succeeds
    result = files["inno-result.json"]
    assert result["scope"] == "account-sign-in-only" and result["installerQualified"] is False
    assert result["modelScope"] == result["browserScope"] == result["installerMode"] == "not run"
    assert result["privateCredentialRemoved"] is True and not (tmp_path / "stage").exists()
    assert signed_out == [("owned-user", "owned-viewer" if sign_in_succeeds else None)]
    assert not any(phase in result for phase in ("fresh", "seed", "repair", "retained"))
    assert "private" not in json.dumps(result).replace("privateCredentialRemoved", "")


def test_account_only_refuses_even_an_empty_delivered_credential_before_account_effects(monkeypatch):
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "")
    monkeypatch.setattr(case.account, "saved", lambda *args: pytest.fail("Account preparation was read"))
    with pytest.raises(AssertionError, match="must not receive a model credential"):
        case.run(account_only=True)
