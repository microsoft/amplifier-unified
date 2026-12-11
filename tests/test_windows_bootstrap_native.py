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


def test_packaged_maintenance_observes_exact_recovery_before_offering_new_work():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    route = source[source.index('static PackagedMaintenance PackagedMaintenanceOffer'):source.index('static bool SameMaintenance')]
    assert route.index('launcher-refresh-journal.json') < route.index('PackagedSelectionNeedsUpdate(installed,plan)')
    assert 'MaintenanceHome(root,installed,owned)' in route
    assert 'new PackagedMaintenance(payload,false,Hash(journal)' in route
    assert 'Hash(selection)==Text(setup,"selectionSha256")' in route
    assert 'File.ReadAllBytes(selection).SequenceEqual(Convert.FromBase64String(NativePins.ConsumerPlan))' in route
    assert 'pending["schema"] is int && (int)pending["schema"]==1' in route
    assert 'Text(setup,"selection")==selection' in route
    assert 'Child(' not in route and 'PrivateText(' not in route
    home = source[source.index('static string MaintenanceHome'):source.index('static PackagedMaintenance PackagedMaintenanceOffer')]
    assert 'Hash(identity)==Text(adoption,"identitySha256")' in home
    assert 'Text(binding,"root")==root' in home
    assert 'Text(binding,"identitySha256")==Text(adoption,"identitySha256")' in home


def test_packaged_maintenance_stages_outside_replaced_host_and_never_overwrites_receipts():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    body = source[source.index('static Dictionary<string,object> MaintainPackaged'):source.index('static int PackagedMaintenanceWindow')]
    assert 'using(Storage=Existing(root))' in body
    assert 'offered.Payload??Path.Combine(root,"new")' in body
    assert body.index('ClaimMaintenanceSelection(') < body.index('CopyOrDownload(')
    assert 'ChildPrefix="upgrade-"+attempt+"-child-"' in body
    order = [body.index(value) for value in (
        'CheckHash(archive,Text(delivery,"sha256"))',
        'Extract(archive,payload,200001,8589934592L,true)',
        'CheckHash(manifest,Text(delivery,"manifestSha256"))',
        'arguments.Concat(new[]{"--stop-for-maintenance"})',
        'Storage.EnableToolWrites(root)',
        'Child(python,arguments,environment)',
    )]
    assert order == sorted(order)
    assert body.count('Storage.EnableToolWrites(') == 1
    assert body.index('"Amplifier did not confirm that it stopped."') < body.index('Storage.EnableToolWrites(root)')
    assert body.index('Child(python,arguments,environment)') < body.index('Storage.Validate();') < body.index('return result;')
    assert '"--root",root,"--selection",selection,"--payload",payload' in body
    assert body.count('if(!offered.Recovery) {') == 1
    assert 'if(!offered.Recovery && !Directory.Exists(payload))' in body
    for forbidden in ('"consumer-install.json"', '"application-active.json"', 'Task.Stop', 'schtasks',
                      'File.Delete', 'Directory.Delete', 'Directory.Move', 'OpenInstalled(', 'SecondRun('):
        assert forbidden not in body
    assert 'Flag(result,"dataPreserved",true)' in body
    assert 'Flag(result,"running",false)' in body and 'Flag(result,"ready",false)' in body


def test_packaged_maintenance_recovery_does_not_replay_and_start_requires_a_separate_choice():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    body = source[source.index('static int PackagedMaintenanceWindow'):source.index('static void UpgradeConsumer')]
    assert body.index('DialogResult.Yes') < body.index('MaintainPackaged(root,offered)')
    assert body.count('MaintainPackaged(root,offered)') == 1
    recovery = body[body.index('if(!(bool)outcome["committed"])'):body.index('Start Amplifier now?')]
    assert 'return 0;' in recovery and 'SecondRun(' not in recovery
    assert body.index('Start Amplifier now?') < body.index('return SecondRun(root,Listed(root),true,true)')
    assert body.count('DialogResult.Yes') == 2
    assert 'OpenInstalled(' not in body
    native = (ROOT / 'tests/windows/native_setup.Tests.cs').read_text()
    assert 'MaintenanceChecks(work);' in native
    assert 'same version cannot change sealed archive' in native
    assert 'older setup does not downgrade a newer bootstrap' in native


def test_maintenance_start_reuses_the_installed_entry_observation():
    source = (SCRIPTS / 'windows_bootstrap_native.cs').read_text()
    listed = source[source.index('internal static bool Listed('):source.index('static int OpenInstalled(')]
    assert 'return receipt!=null && Text(receipt,"status")=="installed" &&' in listed
    assert 'File.Exists(Path.Combine(Text(receipt,"folder"),"Amplifier.lnk")) ||' in listed
    assert 'File.Exists(Path.Combine(Text(receipt,"folder"),"Amplifier Unified.lnk")))' in listed
    assert 'catch(Exception) { return false; }' in listed
    assert source.count('Listed(root)') == 2
    native = (ROOT / 'tests/windows/native_setup.Tests.cs').read_text()
    for assertion in ('maintenance start keeps installed entries and succeeds',
                      'maintenance start preserves a launcher failure',
                      'maintenance missing link adds entries before starting',
                      'maintenance absent receipt adds entries before starting',
                      'maintenance unlisted receipt adds entries before starting',
                      'maintenance entry read and start preserve the recorded entries',
                      'maintenance failed entries remain a failure without a start'):
        assert assertion in native


def test_maintenance_stage_length_is_refused_before_payload_creation():
    source = (SCRIPTS / "windows_bootstrap_native.cs").read_text()
    extract = source[source.index('static void Extract('):source.index('static Dictionary<string,string> EnvironmentFor')]
    assert extract.index('Need(target.Length<=240') < extract.index('Storage.CreateDirectory(destination)')
    storage = (SCRIPTS / 'install.ps1').read_text()
    assert 'path.Length > 240' in storage  # The preflight retains the canonical storage bound.
    native = (ROOT / 'tests/windows/native_setup.Tests.cs').read_text()
    assert 'ArchiveRefusal(work,"PathBound",longArchive,"archive-path-length"' in native
    assert 'every installable host path fits the fixed maintenance stage' in native
    assert 'another selection cannot overwrite the claimed fixed slot' in native
    assert 'unbound retained archive cannot be adopted' in native


@pytest.fixture
def maintenance_cleanup(monkeypatch, tmp_path):
    """Execute the actual Setup-authored cleanup against modeled native owners."""
    from contextlib import contextmanager
    from types import SimpleNamespace
    import sys
    source = (SCRIPTS / 'windows_bootstrap_native.cs').read_text()
    body = re.search(r'internal const string MaintenanceCleanupCode=@"(.*?)";', source, re.S).group(1)
    namespace = {'__name__': 'setup_cleanup_fixture'}
    exec(compile(body, '<native-setup-cleanup>', 'exec'), namespace)
    root = tmp_path / 'Amplifier'
    prefix = root / 'host/python'
    home = root / 'app'
    selection = b'exact selected package'
    selected_sha = hashlib.sha256(selection).hexdigest()
    state = {'names': {'new', 'new.zip', 'new.json'}, 'selection': selection,
             'calls': [], 'partial': False, 'request': None, 'handoff': False, 'uninstall': False}
    journal = {'schema': 1, 'done': True, 'packaged': True, 'root': str(root), 'prefix': str(prefix),
               'registration': 'same-task', 'result': 'refreshed',
               'setup': {'root': str(root), 'payload': str(root / 'new'),
                         'selection': str(root / 'new.json'), 'selectionSha256': selected_sha}}
    state['journal'] = json.dumps(journal).encode()

    @contextmanager
    def lock(name):
        state['calls'].append(('lock', name))
        yield

    class PrivateDirectory:
        def __init__(self, path):
            self.path = path

        def read_private(self, name, *, limit):
            value = state['journal'] if name == 'journal' else state['selection']
            if value is None:
                raise FileNotFoundError(name)
            assert len(value) <= limit
            return value

        @contextmanager
        def removal_private(self, name, expected):
            if hashlib.sha256(self.read_private(name, limit=1048576)).hexdigest() != expected:
                raise ValueError('Owned private file changed; removal refused')
            state['calls'].append(('pin', name))
            def remove():
                state['calls'].append(('remove-private', name))
                if name == 'journal':
                    state['journal'] = None
                else:
                    state['names'].remove(name)
                    state['selection'] = None
            yield remove
            state['calls'].append(('unpin', name))

    @contextmanager
    def directory(path, **kwargs):
        yield PrivateDirectory(path)

    class Folder:
        def names(self):
            return sorted(state['names'])

        def remove(self, names):
            assert names == ['new', 'new.zip']
            state['calls'].append(('remove-stage', tuple(names)))
            state['names'].discard('new')
            if state['partial']:
                return {'leftCount': 1}
            state['names'].discard('new.zip')
            return {'leftCount': 0}

    @contextmanager
    def folder(path):
        assert path == root
        yield Folder()

    owner = SimpleNamespace(launcher=prefix, registration='same-task',
                            handoff_in_flight=lambda: state['handoff'])
    def saved_journal(actual_root, setup, saved):
        assert actual_root == root and setup == saved['setup']
        state['calls'].append(('validate-backup', saved['previous']))
    def retain_backup(actual_home, previous, *, proof):
        assert actual_home == home
        if state.get('backup_refused'):
            raise ValueError('Backup ownership could not be retained')
        state['calls'].append(('retain-backup', str(previous), proof))
    modules = {
        'windows_files': SimpleNamespace(address=lambda value: Path(value), directory=directory),
        'windows_removal': SimpleNamespace(folder=folder, same_name=str.casefold),
        'windows_launcher_refresh': SimpleNamespace(_lock=lambda value: lock('refresh'),
            TaskService=lambda value: owner, REQUEST='request', JOURNAL='journal',
            read_json=lambda *args: state['request'], _retain_for_cleanup=retain_backup),
        'windows_consumer_upgrade': SimpleNamespace(_maintenance_journal=saved_journal),
        'windows_uninstall': SimpleNamespace(unfinished=lambda value: state['uninstall']),
        'windows_consumer_payload': SimpleNamespace(prefix=lambda value: prefix,
            read=lambda value: {}, qualification=lambda *args: None, __file__=str(prefix / 'payload.py')),
        'windows_consumer_paths': SimpleNamespace(home=lambda value: home, from_home=lambda value: root),
        'windows_consumer': SimpleNamespace(_one_at_a_time=lambda value: lock('consumer')),
    }
    import amplifier_web
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, 'amplifier_web.' + name, module)
        monkeypatch.setattr(amplifier_web, name, module, raising=False)
    # Only this program's import sees the modeled OS; pathlib keeps the host OS.
    monkeypatch.setitem(sys.modules, 'os', SimpleNamespace(name='nt'))
    monkeypatch.setattr(sys, 'executable', str(prefix / 'python.exe'))
    def invoke(*, no_journal=False, sha=None):
        digest = sha or hashlib.sha256(state['journal']).hexdigest()
        return namespace['cleanup'](str(root), 'absent' if no_journal else digest, selected_sha)
    return state, invoke, journal


def test_maintenance_cleanup_deletes_only_stage_then_selection_then_exact_journal(maintenance_cleanup):
    state, invoke, _ = maintenance_cleanup
    assert invoke() == {'ok': True, 'cleaned': True, 'started': False}
    assert state['names'] == set() and state['journal'] is None
    effects = [row for row in state['calls'] if row[0].startswith('remove')]
    assert effects == [('remove-stage', ('new', 'new.zip')), ('remove-private', 'new.json'),
                       ('remove-private', 'journal')]
    assert state['calls'][:2] == [('lock', 'consumer'), ('lock', 'refresh')]


@pytest.mark.parametrize('refused', [False, True])
def test_repair_backup_proof_survives_stage_cleanup_or_leaves_its_journal(maintenance_cleanup, refused):
    state, invoke, journal = maintenance_cleanup
    journal['previous'] = str(Path(journal['root']) / 'launcher-1.0.0-12345678')
    journal['setupBaseline'] = {'manifestSha256': 'a' * 64,
                              'snapshot': {'sha256': 'b' * 64, 'files': 42, 'bytes': 1024}}
    state['journal'] = json.dumps(journal).encode()
    state['backup_refused'] = refused
    if refused:
        with pytest.raises(ValueError, match='Backup ownership'):
            invoke()
        assert state['journal'] is not None and state['names'] == {'new', 'new.zip', 'new.json'}
        assert not any(row[0].startswith('remove') for row in state['calls'])
    else:
        assert invoke()['cleaned']
        transfer = ('retain-backup', journal['previous'], journal['setupBaseline'])
        removal = ('remove-private', 'journal')
        assert state['calls'].index(transfer) < state['calls'].index(removal)
        assert state['journal'] is None


def test_maintenance_cleanup_partial_removal_keeps_authority_and_can_resume(maintenance_cleanup):
    state, invoke, _ = maintenance_cleanup
    before = state['journal']
    state['partial'] = True
    with pytest.raises(ValueError, match='still in use'):
        invoke()
    assert state['journal'] == before and state['selection'] is not None
    assert state['names'] == {'new.zip', 'new.json'}
    state['partial'] = False
    assert invoke()['cleaned'] is True
    assert state['names'] == set() and state['journal'] is None


def test_maintenance_cleanup_crash_after_selection_removal_retires_only_exact_journal(maintenance_cleanup):
    state, invoke, _ = maintenance_cleanup
    state['names'] = set()
    state['selection'] = None
    assert invoke()['cleaned'] is True
    assert [row for row in state['calls'] if row[0] == 'remove-private'] == [('remove-private', 'journal')]


@pytest.mark.parametrize('change', ['unfinished', 'other-root', 'other-selection', 'other-registration',
                                    'journal-changed', 'selection-changed', 'missing-selection',
                                    'alias', 'request', 'handoff', 'uninstall'])
def test_maintenance_cleanup_refuses_changed_or_unsettled_authority_before_removal(maintenance_cleanup, change):
    state, invoke, journal = maintenance_cleanup
    expected = hashlib.sha256(state['journal']).hexdigest()
    if change == 'unfinished': journal['done'] = False
    elif change == 'other-root': journal['setup']['root'] += '-other'
    elif change == 'other-selection': journal['setup']['selectionSha256'] = 'f' * 64
    elif change == 'other-registration': journal['registration'] = 'another-task'
    elif change == 'journal-changed': journal['extra'] = 'changed after discovery'
    elif change == 'selection-changed': state['selection'] = b'different selection'
    elif change == 'missing-selection': state['names'].remove('new.json')
    elif change == 'alias': state['names'].add('NEW')
    elif change == 'request': state['request'] = {'status': 'open'}
    elif change == 'handoff': state['handoff'] = True
    elif change == 'uninstall': state['uninstall'] = True
    state['journal'] = json.dumps(journal).encode()
    with pytest.raises(ValueError):
        invoke(sha=expected if change == 'journal-changed' else None)
    assert not any(row[0].startswith('remove') for row in state['calls'])


def test_maintenance_cleanup_prejournal_selection_requires_no_journal(maintenance_cleanup):
    state, invoke, _ = maintenance_cleanup
    with pytest.raises(ValueError, match='journal is present'):
        invoke(no_journal=True)
    state['journal'] = None
    assert invoke(no_journal=True, sha='absent')['cleaned'] is True
    assert state['names'] == set()


def test_maintenance_failure_keeps_bounded_private_stdout_without_accepting_exit_two():
    source = (SCRIPTS / 'windows_bootstrap_native.cs').read_text()
    child = source[source.index('static string Child('):source.index('static string Helper(')]
    assert 'Drain(process.StandardOutput,1048576,true)' in child
    failure = child[child.index('if(process.ExitCode!=0)'):]
    assert 'ChildPrefix.StartsWith("upgrade-",StringComparison.Ordinal)' in failure
    assert 'name+".stdout.txt"),stdout.Result' in failure
    assert 'failure.Add("stdoutCharacterLimit",1048576)' in failure
    assert 'Need(process.ExitCode==0' in failure
    assert 'Console.Write' not in failure


def test_resumed_maintenance_verifies_retained_archive_without_installed_python():
    source = (SCRIPTS / 'windows_bootstrap_native.cs').read_text()
    body = source[source.index('static Dictionary<string,object> MaintainPackaged'):source.index('static int PackagedMaintenanceWindow')]
    recovery = body[body.index('if(offered.Recovery || offered.Retry)'):body.index('var arguments=')]
    assert recovery.index('CheckHash(archive,') < recovery.index('CheckExtracted(archive,payload,')
    assert 'Child(' not in recovery and 'ConsumerPython(' not in recovery
    native = (ROOT / 'tests/windows/native_setup.Tests.cs').read_text()
    for assertion in ('retained verification needs no installed host',
                      'changed retained source refuses before execution',
                      'unlisted retained source refuses before execution',
                      'retained source remains pinned after verification'):
        assert assertion in native


def test_completed_failed_repair_reuses_only_verified_stage_on_a_new_explicit_choice():
    source = (SCRIPTS / 'windows_bootstrap_native.cs').read_text()
    offer = source[source.index('static PackagedMaintenance PackagedMaintenanceOffer'):source.index('static bool SameMaintenance')]
    assert 'Text(pending,"result")=="rolled-back" || Text(pending,"result")=="unchanged"' in offer
    assert 'File.ReadAllBytes(selection).SequenceEqual(Convert.FromBase64String(NativePins.ConsumerPlan))' in offer
    assert 'new PackagedMaintenance(payload,!retry,Hash(journal),digest,retry)' in offer
    body = source[source.index('static Dictionary<string,object> MaintainPackaged'):source.index('static int PackagedMaintenanceWindow')]
    assert body.index('CheckExtracted(archive,payload,') < body.index('"--retry-completed",offered.OperationSha')
    assert '"--retry-evidence",Path.Combine(root,"upgrade-"+attempt+"-previous.json")' in body
    assert 'ConsumerPython(' not in body
    window = source[source.index('static int PackagedMaintenanceWindow'):source.index('static void UpgradeConsumer')]
    assert window.index('Say(question,MessageBoxButtons.YesNo') < window.index('MaintainPackaged(root,offered)')
    assert 'cleanup.Retry && !Flag(result,"committed",true)' in window
