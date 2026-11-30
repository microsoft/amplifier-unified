"""Build-boundary tests; actual compiled Windows/clean-user checks are separate."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
SPEC = importlib.util.spec_from_file_location("native_bootstrap_builder", SCRIPTS / "windows_bootstrap_native.py")
builder = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(builder)


def test_storage_is_exact_existing_owner_and_sources_are_complete(tmp_path):
    result = builder.prepare(SCRIPTS, tmp_path / "native")
    body = re.findall(r"Add-Type -TypeDefinition @'\n(.*?)\n'@", (SCRIPTS / "install.ps1").read_text(), re.S)
    assert (tmp_path / "native/InstallStorage.cs").read_bytes() == (body[0] + "\n").encode()
    assert (tmp_path / "native/NativeInstaller.cs").read_bytes() == (SCRIPTS / "windows_bootstrap_native.cs").read_text(encoding="utf-8").encode("utf-8")
    for name, item in result["sources"].items():
        data = (tmp_path / "native" / name).read_bytes()
        assert item == {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    assert not result["compiled"] and not result["signed"] and not result["published"]
    assert result["powershellExecutionOnTarget"] is False
    assert json.loads((tmp_path / "native/build-inputs.json").read_text()) == result


def test_create_new_does_not_replace_prior_artifacts(tmp_path):
    target = tmp_path / "existing"
    target.mkdir()
    (target / "keep").write_bytes(b"prior evidence")
    with pytest.raises(ValueError, match="absent"):
        builder.prepare(SCRIPTS, target)
    assert (target / "keep").read_bytes() == b"prior evidence"
    assert list(target.iterdir()) == [target / "keep"]


@pytest.mark.parametrize("consumer", [False, True])
def test_standalone_compiler_input_declares_framework_not_transport_bypass(tmp_path, consumer):
    output = tmp_path / "native"
    builder.prepare(SCRIPTS, output, consumer=consumer_plan() if consumer else None)
    source = (output / "NativeInstaller.cs").read_text(encoding="utf-8")
    target = '[assembly:System.Runtime.Versioning.TargetFramework(".NETFramework,Version=v4.8")]'
    assert source.count(target) == 1
    assert source.index(target) < source.index("namespace UnifiedBootstrap")
    assert "ServerCertificateValidationCallback" not in source
    assert "ServicePointManager.SecurityProtocol=" not in source
    assert "SslProtocols" not in source


@pytest.mark.parametrize("mutation", ["storage", "helper", "license"])
def test_missing_canonical_inputs_fail_before_output(tmp_path, mutation):
    source = tmp_path / "source"
    source.mkdir()
    original = (SCRIPTS / "install.ps1").read_text()
    if mutation == "storage":
        original = original.replace("public sealed class InstallStorage", "public sealed class Unrelated")
    elif mutation == "helper":
        original = original.replace("sha256 = '0cdc5b", "digest = '0cdc5b")
    else:
        original = original.replace("'LICENSE-MIT' =", "'LICENSE-OTHER' =")
    (source / "install.ps1").write_text(original)
    with pytest.raises(ValueError):
        builder.prepare(source, tmp_path / "must-not-exist")
    assert not (tmp_path / "must-not-exist").exists()


def test_pins_come_from_reviewed_capsule_and_helper_sources():
    pins = builder.sources(SCRIPTS)["NativePins.cs"].decode()
    assert 'Source="d9b26e7bb3c5270d377520b82e498111384e931d"' in pins
    assert 'Version="0.65.0"' in pins
    assert 'UvVersion="0.13.7"' in pins
    assert 'UvHash="0cdc5b38fe5a8168ed6a25814f5ba43c21d313dd3187314fccb37b7cec46e021"' in pins
    assert 'GitHash="e3bf78351fe777fba47ddee5950082f8a98bb0f02604fdc7ba3ee2cb68ffa877"' in pins
    # Consumer setup's complete Git for Windows has its own owner and checks.
    assert 'ShellGitHash="0dae059764ba7c447c9604eb6cb0f4afaf2d90b003ecf1c8cf2dbe5a13e4442c"' in pins
    assert "[REDACTED]" not in pins


def test_launcher_receipt_is_published_after_audit_before_launcher_reads_it():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    audit = source.index('checker,"--audit-source"')
    receipt = source.index('PrivateText(Path.Combine(Storage.Root,"prototype.json")')
    check = source.index('launcher,"--check"')
    shortcut = source.index("var shortcut=Shortcut(")
    assert audit < receipt < check < shortcut


def test_native_script_setup_explains_pause_and_reopens_saved_operation_for_recovery():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    window = source[source.index('static int InstallWindow('):]
    assert 'Setup pauses Amplifier through its existing background service' in window
    assert 'leaves it stopped until you choose Start' in window
    assert 'First stop Amplifier using its existing service command' not in window
    entry = source[source.index('static int ConsumerWindow('):source.index('static int InstallWindow(')]
    assert entry.index('if(state=="adoption-pending")') < entry.index('return InstallWindow(root,state)')
    recovery = entry[entry.index('static int AdoptionRecoveryWindow('):]
    assert recovery.index('"--observe"') < recovery.index('MessageBoxButtons.YesNo') < recovery.index('"--rollback"')
    assert '"--operation-id",Convert.ToString(operation["id"])' in recovery
    assert '"--adopt"' not in recovery and 'RemoveUnfinished(' not in recovery
    assert 'if(created && !Installed && !File.Exists(Path.Combine(root,"consumer-adoption-operation.json")))' in source


def test_background_shortcut_and_initial_launch_select_windowless_interpreter():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    assert source.count('background?Path.Combine(Path.GetDirectoryName(python),"pythonw.exe"):python') == 2
    assert "shortcut.TargetPath=entry;" in source
    assert 'Process.Start(new ProcessStartInfo(entry,' in source
    assert "Installed windowless launcher missing." in source
    launcher = (SCRIPTS / "windows_prototype_launch.py").read_text()
    assert "if sys.stdin is None:" in launcher
    assert "owner_notice(" in launcher
    assert "Amplifier will not import it or bypass a browser warning." in launcher
    assert "elif not args.check and sys.stdin.isatty():" in launcher


def consumer_plan():
    artifact = {"url": "https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/amplifier_unified-1.2.3-py3-none-any.whl",
                "sha256": "a" * 64, "bytes": 12345}
    return {"schema": 1, "kind": "windows-consumer-preview", "source": "b" * 40,
            "version": "1.2.3", "python": "3.13.17", "artifact": artifact,
            "graph": [{"name": "amplifier-unified", "version": "1.2.3",
                "url": "https://github.com/microsoft/amplifier-unified", "revision": "b" * 40,
                "delivery": {key: artifact[key] for key in ("url", "sha256")}}]}


def complete_plan():
    return {"schema": 2, "kind": "windows-consumer-packaged", "source": "b" * 40, "version": "1.2.3",
            "bytes": 1024, "delivery": {"url": "https://github.com/microsoft/amplifier-unified/releases/download/v1.2.3/amplifier-unified-1.2.3-windows-x86_64.zip",
                "sha256": "a" * 64, "manifestSha256": "c" * 64, "target": "windows-x86_64"}}


def test_complete_plan_binds_archive_and_command_at_native_build_boundary(tmp_path):
    import base64
    plan = complete_plan()
    with pytest.raises(ValueError, match="Compile"):
        builder.sources(SCRIPTS, consumer=plan)
    command = b"MZ fixture native command, never executed"
    report = builder.prepare(SCRIPTS, tmp_path / "complete", consumer=plan, command=command)
    pins = (tmp_path / "complete/NativePins.cs").read_text()
    assert base64.b64encode(builder.consumer_plan(plan)).decode() in pins
    assert base64.b64encode(command).decode() in pins
    assert report["consumerNativeAcceptance"] is False and report["signed"] is False


@pytest.mark.parametrize("change", ["schema", "source", "version", "url", "target", "hash", "size", "extra"])
def test_complete_native_plan_refuses_unbound_inputs(change):
    plan = complete_plan()
    if change == "schema": plan["schema"] = True
    elif change == "source": plan["source"] = "main"
    elif change == "version": plan["version"] = "2.0.0"
    elif change == "url": plan["delivery"]["url"] = "https://files.pythonhosted.org/host.zip"
    elif change == "target": plan["delivery"]["target"] = "darwin-x86_64"
    elif change == "hash": plan["delivery"]["manifestSha256"] = "not a digest"
    elif change == "size": plan["bytes"] = True
    else: plan["command"] = "arbitrary executable"
    with pytest.raises(ValueError):
        builder.consumer_plan(plan)


def test_consumer_no_argument_plan_is_embedded_at_build_not_a_moving_download(tmp_path):
    import base64
    plan = consumer_plan()
    raw = builder.consumer_plan(plan)
    output = tmp_path / "consumer-build"
    report = builder.prepare(SCRIPTS, output, consumer=plan)
    pins = (output / "NativePins.cs").read_text()
    assert 'ConsumerPlan="' + base64.b64encode(raw).decode() + '"' in pins
    assert report["consumerPlanSha256"] == hashlib.sha256(raw).hexdigest()
    assert "/target:winexe" in report["compilerOptions"]
    assert report["source"] == plan["source"] and report["version"] == plan["version"]
    assert not report["signed"] and not report["published"] and not report["consumerNativeAcceptance"]


@pytest.mark.parametrize("change", ["source", "moving-app", "wrong-hash", "wrong-version",
                                  "custom-repo", "source-type", "duplicate", "unsorted",
                                  "arbitrary-command", "path-escape", "unknown-delivery"])
def test_consumer_build_plan_refuses_unbound_or_executable_inputs(change):
    plan = consumer_plan()
    if change == "source":
        plan["source"] = "main"
    elif change == "moving-app":
        plan["artifact"]["url"] = "https://github.com/microsoft/amplifier-unified/releases/latest/download/app.whl"
    elif change == "wrong-hash":
        plan["artifact"]["sha256"] = "x"
    elif change == "wrong-version":
        plan["graph"][0]["version"] = "2.0.0"
    elif change == "custom-repo":
        plan["graph"][0]["url"] = "https://github.com/other/app"
    elif change == "source-type":
        plan["graph"][0]["url"] = []
    elif change == "duplicate":
        plan["graph"].append(dict(plan["graph"][0]))
    elif change == "unsorted":
        plan["graph"].append({"name": "a-package", "version": "1.0"})
    elif change == "arbitrary-command":
        plan["command"] = "never execute"
    elif change == "path-escape":
        plan["graph"][0]["subdirectory"] = "../other"
    else:
        plan["graph"].append({"name": "z-package", "version": "1.0", "delivery": {}})
    with pytest.raises(ValueError):
        builder.consumer_plan(plan)


def test_complete_setup_routes_legacy_receipt_to_explicit_upgrade_without_fresh_install():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    route = source[source.index('static bool OffersPackagedUpgrade'):source.index('static void UpgradeConsumer')]
    assert 'Text(plan,"kind")!="windows-consumer-packaged"' in route
    assert 'Text(installed,"kind")=="windows-consumer-preview"' in route
    assert 'owned.HoldFile(receipt,false)' in route
    window = source[source.index('static int UpgradeWindow'):source.index('static int OpenInstalled')]
    assert 'keep its chats and settings' in window and 'Stop Amplifier' in window
    assert window.index('DialogResult.Yes') < window.index('UpgradeConsumer(root)')
    assert 'SecondRun(root,false,true,false)' in window
    assert 'OffersPackagedUpgrade(root)?UpgradeWindow(root):OpenInstalled(root)' in source
    assert 'InstallConsumer(' not in window and 'RemoveUnfinished(' not in window


def test_complete_upgrade_stages_exact_bytes_and_defers_service_changes_to_payload_owner():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    upgrade = source[source.index('static void UpgradeConsumer'):source.index('static int UpgradeWindow')]
    assert 'consumer-upgrade-selection.json' in upgrade
    assert 'File.ReadAllBytes(selection).SequenceEqual(selected)' in upgrade
    assert upgrade.index('PrivateText(selection,Utf8.GetString(selected))') < upgrade.index('Extract(archive,host')
    assert 'if(!Directory.Exists(host))' in upgrade and 'else Storage.EnsureDirectory(host)' in upgrade
    assert 'CheckHash(archive,Text(delivery,"sha256"))' in upgrade
    assert 'CheckHash(manifest,Text(delivery,"manifestSha256"))' in upgrade
    assert 'File.ReadAllBytes(command).SequenceEqual(bytes)' in upgrade
    assert upgrade.index('CheckHash(manifest') < upgrade.index('Child(python')
    assert '"-B","-I","-m",\n                    "amplifier_web.windows_consumer_upgrade","--root",root,"--selection",selection' in upgrade
    assert 'result["committed"] is bool && (bool)result["committed"]' in upgrade
    for forbidden in ('"tool","install"', '"pip"', 'Helper(', 'RemoveUnfinished(', 'Delete(', 'consumer-install.json"),Json.Serialize', 'schtasks'):
        assert forbidden not in upgrade
    assert 'Text(previous,' not in upgrade  # Pending receipt contains no helper fields.
    assert 'result["ok"] is bool && (bool)result["ok"]' in upgrade
    assert 'Text(result,"revision")==Text(plan,"source")' in upgrade
    assert 'ChildPrefix="upgrade-"+attempt+"-child-"' in upgrade


def test_packaged_upgrade_pending_journal_requires_same_selection_before_reentry():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    route = source[source.index('static bool OffersPackagedUpgrade'):source.index('static void UpgradeConsumer')]
    assert 'launcher-refresh-journal.json' in route
    assert 'pending.TryGetValue("done",out done)' in route
    assert 'Text(pending,"kind")=="packaged-upgrade" && Text(pending,"root")==root' in route
    assert 'Hash(selection)==Text(pending,"selectionSha256")' in route
    assert 'SequenceEqual(Convert.FromBase64String(NativePins.ConsumerPlan))' in route
    assert route.index('Text(pending,"kind")') < route.index('return true;')
