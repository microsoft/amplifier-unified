"""Admission, provenance and no-replay contracts of actual hosted Inno tests."""
from contextlib import contextmanager
import ctypes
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
    assert job["if"] == "${{ github.event_name == 'workflow_dispatch' && (inputs.online_installer || inputs.account_only || inputs.current_account) }}"
    assert job["runs-on"] == "${{ inputs.target == 'windows-aarch64' && 'windows-11-arm' || 'windows-2025' }}"
    assert job["env"][case.account.OPT_IN] == "1"
    keys = [(index, step) for index, step in enumerate(job["steps"])
            if "CONSUMER_QUALIFICATION_OPENAI_API_KEY" in step.get("env", {})]
    assert len(keys) == 1
    index, step = keys[0]
    assert step["if"] == "${{ !inputs.account_only }}"
    assert step["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run ${{ inputs.current_account && '--current-account' || '' }}"
    diagnostic, cleanup, upload = job["steps"][index + 1:]
    assert diagnostic["if"] == "${{ inputs.account_only }}" and not diagnostic.get("env")
    assert diagnostic["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py run --account-only"
    assert cleanup["if"] == upload["if"] == "always()"
    assert cleanup["run"].splitlines()[0] == "python -I -B tests/fixtures/consumer_inno_native.py cleanup ${{ inputs.current_account && '--current-account' || '' }}"
    assert not cleanup.get("env") and not upload.get("env")
    preparation = job["steps"][index - 1]
    assert "--current-account" in preparation["run"]
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in preparation.get("env", {})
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


CURRENT = {"sid": "S-1-5-21-1-2-3-500", "desktopSession": 2, "logonType": 2,
           "elevated": True, "memberOfAdministrators": True, "integrityLevel": "0x3000", "elevationType": 1}


@pytest.fixture
def current_case(tmp_path, monkeypatch):
    stage, exchange, root, home = (tmp_path / name for name in ("stage", "exchange", "Amplifier", "home"))
    stage.mkdir(); exchange.mkdir(); home.mkdir()
    (tmp_path / "Temp").mkdir()
    private_root = tmp_path / "Temp/amplifier-inno-12345-1"
    prepared = {"target": "windows-aarch64", "version": "0.141.17", "revision": "a" * 40,
                "stage": str(stage), "exchange": str(exchange), "python": "runner-python"}
    private, saved, calls = {}, {"prepared.json": prepared}, []
    @contextmanager
    def directory(selected, *, create=False):
        assert selected == stage
        calls.append(("private", create))
        def publish(name, raw):
            assert name not in private
            private[name] = raw
            private_root.mkdir(exist_ok=True)
            (private_root / name).write_bytes(raw)
        def read(name, *, limit):
            if name not in private:
                raise FileNotFoundError(name)
            assert limit == 64 * 1024
            return private[name]
        def remove(name, digest):
            assert case.hashlib.sha256(private[name]).hexdigest() == digest
            del private[name]
            (private_root / name).unlink()
        yield SimpleNamespace(publish_private=publish, read_private=read, remove_private=remove,
                              _pins=[(private_root, 1, (1, 2, 3), True)])
    native = {"identity": (1, 2, 3)}
    def cleanup_open(path, **kwargs):
        assert path == private_root and kwargs == {"directory": True, "cleanup": True, "exclusive": True}
        calls.append(("directory-handle", path))
        return 10
    def disposition(handle, kind, pointer, size):
        assert handle == 10 and kind == 4 and size == 1
        calls.append(("empty-directory-disposition", handle))
        private_root.rmdir()
        return True
    def cleanup_load(name, path):
        assert name == "inno_private_cleanup" and path == stage / "amplifier_web/windows_files.py"
        api = SimpleNamespace(open=cleanup_open, validate_acl=lambda *args, **kwargs: None,
                              info=lambda *args, **kwargs: native["identity"], close=lambda h: calls.append(("close", h)),
                              SetFileInformationByHandle=disposition, ok=lambda value: value)
        return SimpleNamespace(_API=lambda: api, _identity=lambda v: v, BYTE=ctypes.c_ubyte, C=ctypes)
    monkeypatch.setattr(case, "current_private", directory)
    monkeypatch.setattr(case, "load", cleanup_load)
    monkeypatch.setattr(case, "current_token", lambda: dict(CURRENT))
    monkeypatch.setattr(case.account, "installation_folder", lambda: root)
    monkeypatch.setattr(case.account, "folders", lambda: (stage, exchange))
    monkeypatch.setattr(case.account, "saved", saved.get)
    monkeypatch.setattr(case.account, "save", lambda name, value: saved.__setitem__(name, value))
    monkeypatch.setattr(case.account, "task", lambda *args: {"exists": False})
    monkeypatch.setattr(case.sysconfig, "get_platform", lambda: "win-arm64")
    monkeypatch.setattr(case.sys, "getwindowsversion", lambda: SimpleNamespace(build=26200, product_type=1), raising=False)
    monkeypatch.setattr(case.Path, "home", lambda: home)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    for name in ("AMPLIFIER_WEB_HOME", "AMPLIFIER_HOME", "CONSUMER_QUALIFICATION_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("create_signed_in_account", "sign_in", "sign_out", "create_user", "remove_account", "remove_profile", "cleanup"):
        monkeypatch.setattr(case.account, name, lambda *args, **kwargs: pytest.fail("Current account lifecycle was touched"))
    return SimpleNamespace(stage=stage, exchange=exchange, root=root, home=home, prepared=prepared,
                           private=private, private_root=private_root, saved=saved, calls=calls, native=native)


@pytest.mark.parametrize("change", [{"desktopSession": 0}, {"logonType": 3}, {"sid": "S-1-5-18"}])
def test_current_account_requires_native_interactive_identity(monkeypatch, change):
    guarded = []
    monkeypatch.setattr(case.account, "require_disposable_runner", lambda: guarded.append(True))
    monkeypatch.setattr(case.account, "token_facts", lambda: {**CURRENT, **change})
    with pytest.raises(AssertionError, match="interactive hosted account"):
        case.current_token()
    assert guarded == [True]


def test_native_private_probe_runs_in_preparation_without_api_credential(current_case):
    c = current_case
    assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in case.os.environ
    assert case.prepare_current(c.prepared)
    report = c.saved["inno-admission.json"]
    assert report["privateFileRoundTrip"] is True
    assert report["identity"]["privateRoot"] == str(c.private_root)
    assert set(c.private) == {"identity.json"}
    assert not c.private_root.is_relative_to(c.root) and not c.private_root.is_relative_to(c.stage)


def test_native_private_probe_refusal_is_finite_before_secret_or_installer(current_case, monkeypatch):
    c = current_case
    def refused(*args, **kwargs):
        raise PermissionError("private custody detail")
    monkeypatch.setattr(case, "current_private", refused)
    assert not case.prepare_current(c.prepared)
    report = c.saved["inno-admission.json"]
    assert report["errorType"] == "PermissionError" and report["ok"] is False
    assert "private custody detail" not in json.dumps(report)
    assert not c.private_root.exists() and not c.root.exists()


@pytest.mark.parametrize("occupied", ["installation", "data", "task", "created-account", "admission", "home-override"])
def test_current_account_refuses_existing_state_before_private_or_installer_effects(current_case, monkeypatch, occupied):
    c = current_case
    if occupied == "installation": c.root.mkdir()
    elif occupied == "data": (c.home / ".amplifier").mkdir()
    elif occupied == "task": monkeypatch.setattr(case.account, "task", lambda *args: {"exists": True})
    elif occupied == "created-account": c.saved["ownership.json"] = {"user": "existing"}
    elif occupied == "admission": c.private_root.mkdir()
    else: monkeypatch.setenv("AMPLIFIER_WEB_HOME", str(c.home))
    with pytest.raises(AssertionError):
        case.current_fresh(c.prepared)
    assert c.private == {} and c.calls == []


@pytest.mark.parametrize("changed", ["sid", "desktopSession", "selection", "root"])
def test_current_identity_is_exact_before_every_phase_and_cleanup(current_case, monkeypatch, changed):
    c = current_case
    case.current_fresh(c.prepared)
    if changed in {"sid", "desktopSession"}:
        monkeypatch.setattr(case, "current_token", lambda: {**CURRENT, changed: "different"})
    else:
        identity = json.loads(c.private["identity.json"])
        identity[changed] = "different"
        c.private["identity.json"] = json.dumps(identity).encode()
    with pytest.raises(AssertionError, match="account, session or selection changed"):
        case.current_identity(c.stage, c.prepared)


def test_current_account_reuses_four_phases_without_account_or_rdp_effects(current_case, monkeypatch):
    c, phases = current_case, []
    assert case.prepare_current(c.prepared)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    def child(prepared, program, phase, **kwargs):
        assert "CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in case.os.environ
        phases.append((phase, program))
        assert ("connection.json" in c.private) is (phase in {"fresh", "seed"})
        return {"ok": True, "python": "installed-python"}
    monkeypatch.setattr(case, "current_child", child)
    assert case.run_current()
    assert phases == [("fresh", "runner-python"), ("seed", "installed-python"),
                      ("repair", "runner-python"), ("retained", "installed-python")]
    assert "connection.json" not in c.private
    report = c.saved["inno-result.json"]
    assert report["identity"]["token"]["elevated"] is True and "not standard-user" in report["scope"]
    assert "private-test-key" not in json.dumps(c.saved)


def test_refused_current_admission_does_not_remove_preexisting_private_file(current_case, monkeypatch):
    c = current_case
    c.private_root.mkdir()
    secret = c.private_root / "connection.json"
    secret.write_bytes(b"foreign")
    assert not case.prepare_current(c.prepared)
    assert secret.read_bytes() == b"foreign" and c.calls == []


def test_current_cleanup_without_admission_never_touches_existing_installation(current_case):
    c = current_case
    c.root.mkdir()
    assert case.cleanup_current()
    assert c.root.is_dir() and c.calls == [] and c.saved["inno-cleanup.json"]["admitted"] is False


def test_state_appearing_after_preparation_refuses_installer_and_cleanup(current_case, monkeypatch):
    c = current_case
    assert case.prepare_current(c.prepared)
    c.root.mkdir()
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    monkeypatch.setattr(case, "current_child", lambda *args, **kwargs: pytest.fail("A foreign installation was touched"))
    assert not case.run_current()
    assert not case.cleanup_current()
    assert c.root.is_dir() and "connection.json" not in c.private


def test_current_cleanup_preserves_changed_identity_and_key(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    with case.current_private(c.stage) as private:
        private.publish_private("connection.json", b"private-key")
    monkeypatch.setattr(case, "current_token", lambda: {**CURRENT, "desktopSession": 9})
    monkeypatch.setattr(case, "current_child", lambda *args, **kwargs: pytest.fail("Uninstall was attempted"))
    assert not case.cleanup_current()
    assert c.private["connection.json"] == b"private-key"


def test_current_run_retains_original_failure_when_credential_cleanup_refuses(current_case, monkeypatch):
    c = current_case
    assert case.prepare_current(c.prepared)
    monkeypatch.setenv("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "private-test-key")
    def child(*args, **kwargs):
        monkeypatch.setattr(case, "current_token", lambda: {**CURRENT, "desktopSession": 9})
        raise TimeoutError("private subprocess message")
    monkeypatch.setattr(case, "current_child", child)
    assert not case.run_current()
    report = c.saved["inno-result.json"]
    assert report["errorType"] == "TimeoutError"
    assert report["credentialCleanup"]["errorType"] == "AssertionError"
    assert report["privateCredentialRemoved"] is False
    assert "connection.json" in c.private
    assert "private subprocess message" not in json.dumps(report)


def test_current_cleanup_uses_product_uninstall_and_retains_account(current_case, monkeypatch):
    c, phases = current_case, []
    case.current_fresh(c.prepared)
    c.root.mkdir()
    (c.exchange / "fresh.started").write_text("123")
    def child(prepared, program, phase, **kwargs):
        phases.append(phase)
        c.root.rmdir()
        return {"ok": True, "certificateAbsent": True}
    monkeypatch.setattr(case, "current_child", child)
    assert case.cleanup_current()
    assert phases == ["cleanup"]
    assert c.saved["inno-cleanup.json"]["runnerAccountRetained"] is True
    assert not c.private_root.exists() and c.saved["inno-cleanup.json"]["privateDirectoryRemoved"] is True


def test_private_cleanup_refuses_changed_directory_handle(current_case):
    c = current_case
    assert case.prepare_current(c.prepared)
    c.native["identity"] = (1, 2, 4)
    assert not case.cleanup_current()
    assert c.private_root.is_dir()
    assert not any(call[0] == "empty-directory-disposition" for call in c.calls)
    assert ("close", 10) in c.calls


def test_private_cleanup_never_walks_or_removes_unknown_entries(current_case):
    c = current_case
    assert case.prepare_current(c.prepared)
    unknown = c.private_root / "unrecognized.txt"
    unknown.write_text("preserve")
    assert not case.cleanup_current()
    assert unknown.read_text() == "preserve"


def test_current_cleanup_rejects_adopted_data_before_uninstall(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    monkeypatch.setattr(case, "bound_host", lambda prepared: (c.root, {"home": c.home}))
    monkeypatch.setattr(case.account, "delete_everything", lambda *args: pytest.fail("Foreign data uninstall"))
    with pytest.raises(AssertionError, match="adopted or foreign"):
        case.current_uninstall(c.stage, c.prepared, None)


def test_current_child_retains_failed_phase_without_printing_private_subprocess_output(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    failed = {"ok": False, "finished": True, "errorType": "PermissionError", "frames": [{"line": 1}]}
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs:
                        SimpleNamespace(returncode=1, stdout=b"private-output", stderr=b"private-error"))
    monkeypatch.setattr(case.account, "read_json", lambda path: failed)
    with pytest.raises(AssertionError, match="no replay") as error:
        case.current_child(c.prepared, "installed-python", "seed", timeout=600)
    assert c.saved["inno-seed.json"] == failed
    assert "private-output" not in str(error.value) + json.dumps(c.saved)


def test_current_child_timeout_retains_partial_report_and_does_not_replay(current_case, monkeypatch):
    c, calls = current_case, []
    case.current_fresh(c.prepared)
    partial = {"finished": False, "steps": [{"name": "seed", "status": "FAIL", "reason": "In progress"}]}
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        raise case.subprocess.TimeoutExpired(argv, kwargs["timeout"], output=b"private output")
    monkeypatch.setattr(case.subprocess, "run", run)
    monkeypatch.setattr(case.account, "read_json", lambda path: partial)
    with pytest.raises(case.subprocess.TimeoutExpired):
        case.current_child(c.prepared, "installed-python", "seed", timeout=600)
    assert len(calls) == 1 and calls[0][1]["timeout"] == 660
    assert c.saved["inno-seed.json"] == partial
    assert "private output" not in json.dumps(c.saved)


def test_failed_cleanup_child_is_not_overwritten_by_outer_cleanup(current_case, monkeypatch):
    c = current_case
    case.current_fresh(c.prepared)
    c.root.mkdir()
    (c.exchange / "fresh.started").write_text("123")
    failed = {"ok": False, "finished": True, "errorType": "PermissionError", "launcherCustody": {"launcherOwner": "administrators"}}
    monkeypatch.setattr(case.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=1))
    monkeypatch.setattr(case.account, "read_json", lambda path: failed)
    assert not case.cleanup_current()
    assert c.saved["inno-cleanup-child.json"] == failed
    assert c.saved["inno-cleanup.json"]["errorType"] == "AssertionError"


def test_launcher_custody_records_closed_native_facts_and_closes_handles(current_case, monkeypatch):
    from amplifier_web import windows_files
    c, closed, freed = current_case, [], []
    case.current_fresh(c.prepared)
    def token_info(handle, kind, buffer, size, needed):
        assert kind == 4  # TokenOwner; never change it.
        needed._obj.value = ctypes.sizeof(ctypes.c_void_p)
        if buffer is not None:
            ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(11)
            return True
        return False
    def security(handle, kind, fields, owner, group, dacl, sacl, descriptor):
        assert handle == 22 and (kind, fields) == (1, 5)
        owner._obj.value, dacl._obj.value, descriptor._obj.value = 12, 13, 14
        return 0
    def control(descriptor, flags, revision):
        flags._obj.value = 0x1004
        revision._obj.value = 1
        return True
    def opened(path):
        assert path == c.root / "bin/amplifier-unified.exe"
        return 22
    api = SimpleNamespace(sid=CURRENT["sid"], GetCurrentProcess=lambda: 1,
        OpenProcessToken=lambda process, access, token: setattr(token._obj, "value", 21) or True,
        GetTokenInformation=token_info, sid_text=lambda sid: "S-1-5-32-544", open=opened,
        GetSecurityInfo=security, GetSecurityDescriptorControl=control,
        LocalFree=lambda value: freed.append(value.value),
        close=lambda handle: closed.append(handle.value if hasattr(handle, "value") else handle),
        ok=lambda result: result)
    monkeypatch.setattr(windows_files, "_API", lambda: api)
    result = case.launcher_custody(c.stage, c.prepared)
    assert result == {"scope": "installed launcher and current token metadata only; not install/cleanup authority",
        "tokenDefaultOwner": "administrators", "launcherOwner": "administrators",
        "daclPresent": True, "daclNonNull": True, "daclProtected": True}
    assert closed == [21, 22] and freed == [14]
    assert "S-1-" not in json.dumps(result)


def test_custody_observation_failure_keeps_original_phase_error(current_case, monkeypatch):
    c = current_case
    (c.stage / "prepared.json").write_text(json.dumps(c.prepared))
    def refused(*args, **kwargs): raise PermissionError("private original detail")
    monkeypatch.setattr(case, "model", refused)
    monkeypatch.setattr(case, "launcher_custody", lambda *args: {"errorType": "FileNotFoundError"})
    assert not case.phase_result(c.stage, c.exchange, "seed", current_account=True)
    report = json.loads((c.exchange / "seed.json").read_text())
    assert report["errorType"] == "PermissionError"
    assert report["launcherCustody"]["errorType"] == "FileNotFoundError"
    assert "private original detail" not in json.dumps(report)


def test_current_private_directory_uses_canonical_token_user_boundary(tmp_path, monkeypatch):
    calls = []
    def directory(path, **kwargs):
        calls.append((path, kwargs))
        return "native-private-context"
    def load(name, path):
        assert path == tmp_path / "amplifier_web/windows_files.py"
        return SimpleNamespace(directory=directory)
    monkeypatch.setattr(case, "load", load)
    monkeypatch.setenv("GITHUB_RUN_ID", "12345")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    monkeypatch.setattr(case.account, "installation_folder", lambda: tmp_path / "local/Amplifier")
    assert case.current_private(tmp_path, create=True) == "native-private-context"
    private = tmp_path / "local/Temp/amplifier-inno-12345-1"
    assert calls == [(private, {"owned_root": private, "create": True})]
