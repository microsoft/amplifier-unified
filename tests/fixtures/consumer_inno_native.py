"""Actual online Inno install/repair on an explicitly disposable hosted runner.

Reuses windows_standard_account_native's account, RDP, task and cleanup owner.
Never run on a kept PC. Inno /SILENT leaves a visible progress window; it does
not qualify wizard interaction. Model phases use the installed native Python
and pinned local HTTPS. The test answers the exact native certificate question.
Combined ARM packages finish the model and same-chat repair phases before their
installed native self-tests. Every native check remains required; its failure
fails the run without discarding completed model and repair receipts. Native
windows, server and private profile must close. Normal supervised startup may
start the installed background shell; the fixture observes it and uses normal
Quit before repair, synthetic native checks and uninstall.
Legacy x64 browser acknowledgment is not rendered UI acceptance.
The opt-in current-account path keeps the already signed-in runner account;
its elevated-account evidence never qualifies the standard-user path.
The retained-native mode uses only original native bytes and synthetic loopback
pages. It needs no installation, service, account change or model credential.
The ordinary-entry-only scope uses the current hosted account and a prepared,
trusted installed host. It records either verified native-process absence or an
exact registered background shell before first visible Explorer entry and one
same-process/window reopen,
not document lifetime, drafts, standard-user behavior or model acceptance.
"""
from __future__ import annotations

import argparse
import asyncio
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
import errno
import hashlib
from importlib import metadata
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import time
import traceback
import uuid

ROOT = Path(__file__).resolve().parents[2]
SELF = "tests/fixtures/consumer_inno_native.py"
# Status + rendering + guarded Explorer/workspace helper, then finite result
# projection and process-absence bookkeeping. The native assertion stays 180s.
NATIVE_PHASE_TIMEOUT = 30 + 60 + 300 + 30
INSTALLERS = {
    "windows-x86_64": {
        "version": "0.141.4",
        "source": "9b751f3a7d313a46971b96be9416c56c9e4f6476",
        "bootstrapSha256": "a9fe9c81f4971a6040716f66a8780b20c13958fb01e740082aae805caa22acf4",
        "sha256": "3a53e2c9d622a9483fce092f058c8d5082ba73b702b86033c9a72bb5ac09988d",
    },
    "windows-aarch64": {
        "version": "0.141.27",
        "source": "1ce1441ea19839e8f8cbb1209252b8987d8dfc08",
        "bootstrapSha256": "4aebf0579b116abf675dbe7e5ba07c46b727506dfb771e4f276a2ba3d9d8126e",
        "sha256": "04f7048e083cb8ab8bef67b3d8a2fabd6b895e3ba575595b467ebdcc6af90e92",
        "desktop": {"source": "c34afabe8bec5f422c10ea16b8180cef66d27c8d", "version": "0.1.0-preview.5",
                    "target": "windows-aarch64", "entrypoint": "Amplifier.exe",
                    "manifestSha256": "decf0a6e3eba462f6dc8b2fbf511797c253998314caf4631ed1524d13664ba92"},
        "webview2Sha256": "10fd2720374297d03886c70bb3ef26dcdf985d55b30ef885da05233037fa0375",
    },
}
RETAINED_NATIVE_SOURCE = "1ce1441ea19839e8f8cbb1209252b8987d8dfc08"
RETAINED_NATIVE_ORIGINAL = {
    "runId": "47005206039", "attempt": 1,
    "source": "c34afabe8bec5f422c10ea16b8180cef66d27c8d", "artifactId": 15672107429,
    "transportSha256": "5f2deb40326ebb071a7690bcec340cbc0d7a415214ce73fd791ab055bb6eb6ff",
}
RETAINED_FOCUS_ORIGINAL = {
    "runId": "47026584704", "attempt": 1,
    "source": "562e485effc33115dfd788d78add9c1185468b85", "artifactId": 15681204461,
    "transportSha256": "a7ed1a282903f95ab5780b1d486b62241d52e56ebc7a9984987bab0d3246b1e0",
}
# Exact literal messages from WorkspaceChecks.cs at this native source only.
# CallerArgumentExpression includes the lambda and its original whitespace.
WORKSPACE_TIMEOUT_SOURCE = "c34afabe8bec5f422c10ea16b8180cef66d27c8d"
WORKSPACE_TIMEOUT_MESSAGES = frozenset([
    "Synthetic workspace did not render.",
    *("Workspace check timed out: " + condition for condition in (
        "() => (view = Descendant<WorkspaceBrowser>(window))?.CoreWebView2 != null",
        "() => Windows().Length == 1",
        "() => firstWindow.IntegratedHeader",
        "() => Hit(firstWindow, ((FrameworkElement)firstWindow.Content).PointToScreen(new Point(220, 15))) == 2",
        "() => firstWindow.IntegratedHeader\n"
        "                && Hit(firstWindow, ((FrameworkElement)firstWindow.Content).PointToScreen(new Point(220, 15))) == 2",
        "() => !firstWindow.IntegratedHeader",
        "() => Windows().Length == 2",
        "() => firstWindow.IsActive",
        "() => Windows().Length == 3",
        "() => Windows().Length == 4",
        "() => setupReceived",
        "() => owner.LocalServiceMessage != null",
        "() => currentWindow.IsActive",
        "() => local.Entries == entries + 1",
        "() => window.Destination == requested && page.Redemptions == redemptions + 1",
        "() => window.IsActive",
        "() => local.Entries == entries + 2",
        "() => local.Entries == entries + 3",
        "() => Descendant<System.Windows.Controls.TextBlock>(failed)?.Text.StartsWith(\n"
        '            "Amplifier could not open its workspace.", StringComparison.Ordinal) == true',
        "() => failed.IsActive",
    )),
    *("Native header state did not settle: " + script for script in (
        "window.amplifierWindow.getState().scale",
        "window.amplifierWindow.getState().visible",
        "Boolean(document.querySelector('iframe')?.contentWindow.document.getElementById('workspace-check'))",
        "window.syntheticEntryReady === true",
    )),
])


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


account = load("inno_standard_account", Path(__file__).with_name("windows_standard_account_native.py"))
api = load("inno_api_model", Path(__file__).with_name("consumer_api_model.py"))
diagnostics = load("inno_failure_facts", ROOT / "amplifier_web/update_diagnostics.py")
START_FAILURE_TYPES = diagnostics.ERROR_TYPES | {
    "SystemExit", "TypeError", "KeyError", "AttributeError", "WindowsServiceError",
    "TaskNotConfirmed", "HiddenConsoleError", "MissingHostDependency", "PrivateFileUnlinked", "PrivateFileUnsettled"}
# Only fixed product locations. A log's arbitrary function/path text is never
# exported, and a recognized traceback is retained evidence, not cause proof.
START_LOG_FILES = {"windows_service.py", "windows_task_runtime.py", "windows_files.py", "windows_jobs.py",
                   "windows_hidden_console.py", "host_dependencies.py", "windows_consumer_desktop.py"}
START_LOG_FUNCTIONS = {"<module>", "__init__", "__post_init__", "_owner", "_read", "owned_spec", "decode",
    "_require_python", "_run", "_supervise", "_supervise_owned", "_launch_python", "_launch_selection",
    "_launch_owned_host", "_host", "_serve_host", "read", "publish", "validate", "phase", "flush",
    "address", "directory", "_check", "_existing", "read_private", "publish_private", "_publication",
    "_publish", "validate_acl", "open", "info", "_local", "contain_current_host", "start", "verify_member",
    "close", "ensure_hidden_console", "prepare_environment", "launch"}
START_LOG_LIMIT = 128 * 1024  # Both canonical owners retain at most this many bytes.


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def failure(error):
    # No arbitrary response body, exception message, credential or source line.
    result = {"errorType": type(error).__name__, "frames": [
        {"file": Path(frame.filename).name, "function": frame.name, "line": frame.lineno}
        for frame in traceback.extract_tb(error.__traceback__)[-10:]]}
    current, seen = error, set()
    for depth in range(4):
        if current is None or id(current) in seen:
            break
        seen.add(id(current))
        detail = getattr(current, "diagnostic_facts", None)
        if type(current).__name__ == "CommandFailure" and isinstance(detail, dict):
            attempts = diagnostics.command_attempts(detail.get("commandAttempts", [detail]))
            if attempts:
                result.setdefault("commandFailures", []).append({"causeDepth": depth, "attempts": attempts})
        certificate = account.certificate_query_facts(getattr(current, "certificate_query", None))
        if certificate is not None:
            result.setdefault("certificateQueries", []).append({**certificate, "causeDepth": depth})
        current = current.__cause__ or current.__context__
    return result


def retained_start_failure(value):
    """Project a later status record, not a conclusion about the failed start."""
    scope = "later saved evidence; no original-cause attribution"
    if value is None:
        return {"scope": scope, "status": "unconfirmed", "code": "no-current-record"}
    if not isinstance(value, dict):
        return {"scope": scope, "status": "unconfirmed", "code": "invalid-record"}
    source, kind = value.get("source"), value.get("errorType")
    safe = {"scope": scope, "status": "observed",
            "source": source if isinstance(source, str) and source in {"host", "launcher"} else "unknown",
            "errorType": kind if isinstance(kind, str) and kind in START_FAILURE_TYPES else "unknown"}
    at = value.get("at")
    if type(at) in (int, float) and math.isfinite(at) and 0 < at < 2**32:
        safe["at"] = at
    details = value.get("details")
    if "details" in value:
        if (not isinstance(details, dict) or not {"stage"} <= set(details) <= {"stage", "errno", "winerror"}
                or not isinstance(details["stage"], str)
                or details["stage"] not in {"task-state", "environment", "workspace", "desktop", "containment"}
                or any(type(code) is not int or not 0 <= code < 2**32
                       for key, code in details.items() if key != "stage")):
            return {"scope": scope, "status": "unconfirmed", "code": "invalid-record"}
        safe["details"] = dict(details)
    return safe


def startup_log_projection(raw):
    """Classify Python traceback tails without retaining any original text."""
    if not isinstance(raw, bytes) or len(raw) > START_LOG_LIMIT:
        raise ValueError("Expected one bounded private startup log")
    frames, kinds, active, limited = [], [], False, False
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if line == "Traceback (most recent call last):":
            active = True
            continue
        if not active:
            continue
        frame = re.fullmatch(r'  File "([^"\r\n]{1,32768})", line ([1-9][0-9]{0,5}), in ([A-Za-z_][A-Za-z_0-9]{0,79}|<module>)', line)
        if frame:
            path, number, function = frame.groups()
            path = path.replace("\\", "/")
            filename = path.rsplit("/", 1)[-1]
            if filename in START_LOG_FILES and path.endswith("/amplifier_web/" + filename):
                if len(frames) < 24:
                    frames.append({"file": filename, "function": function if function in START_LOG_FUNCTIONS else None,
                                   "line": int(number)})
                else:
                    limited = True
        elif line and not line[0].isspace():
            # Qualified class prefixes and message text are discarded together.
            error = re.fullmatch(r'(?:[A-Za-z_][A-Za-z_0-9]*\.)*([A-Za-z_][A-Za-z_0-9]{0,79})(?::.*)?', line)
            if error:
                if len(kinds) < 8:
                    kind = error.group(1)
                    kinds.append(kind if kind in START_FAILURE_TYPES else "unknown")
                else:
                    limited = True
            active = False
    return {"status": "read" if raw else "empty", "bytes": len(raw), "frames": frames,
            "errorTypes": kinds, "limited": limited}


def retained_start_logs(home, spec):
    """Read two existing private tails; never start a process or write a log."""
    from amplifier_web import windows_files
    scope = "retained startup logs; no original-attempt or cause attribution"
    if spec is None:
        return {"scope": scope, "status": "unavailable", "code": "registration-unverified"}
    try:
        if windows_files.address(spec.data_dir) != windows_files.address(home):
            return {"scope": scope, "status": "unavailable", "code": "registration-unverified"}
        with windows_files.directory(home / "config/services", owned_root=home, create=False) as pinned:
            logs = {}
            for owner, name in (("launcher-child", "task-launcher-output.log"), ("host", "task-output.log")):
                try:
                    logs[owner] = startup_log_projection(pinned.read_private(name, limit=START_LOG_LIMIT))
                except FileNotFoundError:
                    logs[owner] = {"status": "absent"}
                except Exception as error:
                    kind = type(error).__name__
                    logs[owner] = {"status": "unreadable", "errorType": kind if kind in START_FAILURE_TYPES else "unknown"}
        return {"scope": scope, "status": "observed", "logs": logs}
    except FileNotFoundError:
        return {"scope": scope, "status": "unavailable", "code": "directory-missing"}
    except Exception as error:
        kind = type(error).__name__
        return {"scope": scope, "status": "unavailable", "code": "private-read-refused",
                "errorType": kind if kind in START_FAILURE_TYPES else "unknown"}


def service_status_projection(value):
    """Fixed health fields only; neither raw output nor saved-failure cause claims."""
    phases = {"task", "process", "target", "listener", "credential", "request", "response", "identity"}
    codes = {"ready", "task_not_running", "process_not_listening", "pin_unverified", "no_owned_listener",
             "http_status", "health_mismatch", "owner_changed", "timeout", "tls_failed", "invalid_response",
             "connection_failed", "inspection_failed"}
    safe = {key: value[key] for key in ("ok", "processVerified", "responding", "probeAttempted")
            if isinstance(value, dict) and type(value.get(key)) is bool}
    if isinstance(value, dict) and "lastFailure" in value:
        safe["lastFailure"] = retained_start_failure(value["lastFailure"])
    detail = value.get("diagnostics") if isinstance(value, dict) else None
    if (isinstance(detail, dict) and isinstance(detail.get("stage"), str) and detail["stage"] in phases
            and isinstance(detail.get("code"), str) and detail["code"] in codes):
        safe_detail = {"stage": detail["stage"], "code": detail["code"]}
        elapsed = detail.get("elapsedMs")
        if type(elapsed) in (int, float) and math.isfinite(elapsed) and 0 <= elapsed < 10**15:
            safe_detail["elapsedMs"] = elapsed
        times = detail.get("phaseMs")
        if isinstance(times, dict):
            safe_detail["phaseMs"] = {key: value for key, value in times.items() if key in phases
                and type(value) in (int, float) and math.isfinite(value) and 0 <= value < 10**15}
        safe["diagnostics"] = safe_detail
    return safe


@contextmanager
def first_failed_service_status(root, paths, steps):
    """Observe the existing owned status command before its failure drops stdout."""
    from amplifier_web import update_diagnostics, updates
    original_process, original_facts = updates.process, update_diagnostics.command_facts
    expected = tuple(map(str, [root / "bin/amplifier-unified.exe", "--data-dir", paths["home"],
        "--workspace", paths["workspace"], "service", "status", "--wait", "60", "--json"]))
    active = ContextVar("inno_owned_service_status", default=None)
    observed = {"scope": "original failed service-status command; no saved-failure cause attribution",
                "status": "unconfirmed", "code": "not-observed"}
    captured = False

    def command_facts(stdout, stderr, returncode, duration):
        facts = original_facts(stdout, stderr, returncode, duration)
        call = active.get()
        if (call is not None and not call and type(returncode) is int
                and -(2**31) <= returncode < 2**32 and returncode != 0):
            result = {"status": "unconfirmed", "code": "invalid-response"}
            try:
                if not isinstance(stdout, bytes) or len(stdout) > 65536:
                    result["code"] = "response-too-large"
                else:
                    value = json.loads(stdout.decode("utf-8"))
                    if isinstance(value, dict) and all(type(value.get(key)) is bool for key in
                            ("ok", "processVerified", "responding", "probeAttempted")):
                        result = {"status": "observed", "serviceStatus": {
                            "exitCode": returncode, "json": service_status_projection(value)}}
            except Exception:
                pass
            # The existing process owner adds truncation facts to this same
            # object after its callback. Keep no raw stdout/stderr reference.
            call.update(result=result, facts=facts)
        return facts

    async def process(*args, **kwargs):
        nonlocal captured
        owned = tuple(map(str, args)) == expected and kwargs.get("cwd") == root
        call = {} if owned else None
        token = active.set(call)
        try:
            return await original_process(*args, **kwargs)
        finally:
            active.reset(token)
            if call and not captured:
                captured = True
                facts = call["facts"]
                observed.pop("code")
                if facts.get("stdoutTruncated") or facts.get("outputLimitExceeded"):
                    observed.update(status="unconfirmed", code="truncated-response")
                else:
                    observed.update(call["result"])
                observed["command"] = diagnostics.command_attempts([facts])

    updates.process, update_diagnostics.command_facts = process, command_facts
    try:
        yield
    except BaseException:
        try:
            steps.report["firstFailedServiceStatus"] = observed
            steps.save()
        except Exception:
            pass  # Optional evidence cannot replace the original start failure.
        raise
    finally:
        updates.process, update_diagnostics.command_facts = original_process, original_facts


def later_start_observation(root, paths):
    """One later status observation; never a replay or the failed start's answer."""
    from amplifier_web import windows_service, windows_task_runtime
    home = paths["home"]
    result = {"scope": "later observation after failed start; original outcome unchanged",
              "status": "unavailable", "code": "inspection-failed"}
    try:
        before_task, spec = windows_service._read(home)
        before = windows_task_runtime.observe(spec) if spec else None
        answer = account.execute([root / "bin/amplifier-unified.exe", "--data-dir", home,
            "--workspace", paths["workspace"], "service", "status", "--json"], cwd=root, timeout=30)
        value = answer.get("json")
        result["serviceStatus"] = {"json": service_status_projection(value)}
        code = answer.get("exitCode")
        if type(code) is int and -(2**31) <= code <= 2**32 - 1:
            result["serviceStatus"]["exitCode"] = code
        logs = retained_start_logs(home, spec)
        after_task, after_spec = windows_service._read(home)
        after = windows_task_runtime.observe(after_spec) if after_spec else None
        registration_same = bool(spec and after_spec == spec and before_task.get("xml") == after_task.get("xml"))
        result["retainedStartupLogs"] = (logs if registration_same else
            {"status": "unavailable", "code": "registration-changed"})
        same = bool(spec and after_spec == spec and before is not None and before == after
                    and before_task.get("xml") == after_task.get("xml")
                    and all(before_task.get(key) == after_task.get(key) for key in ("state", "instances")))
        result.update(status="observed", code="same-owner" if same else "owner-unconfirmed", sameOwner=same)
        result["task"] = {key: after_task[key] for key in ("state", "instances", "lastResult")
                          if type(after_task.get(key)) is int
                          and (-(2**31) if key == "lastResult" else 0) <= after_task[key] < 2**32}
        result["performance"] = (account.performance_after_failure(home, before) if same else
                                 {"status": "unavailable", "code": "owner_unverified"})
    except Exception:
        # This optional read must not mask the failed start or expose raw errors.
        result["collectionFailed"] = True
    return result


def selected(value):
    if (not isinstance(value, dict) or value.get("target") not in {"windows-x86_64", "windows-aarch64"}
            or not re.fullmatch(r"\d+\.\d+\.\d+", value.get("version", ""))
            or not re.fullmatch(r"[a-f0-9]{40}", value.get("revision", ""))
            or value.get("channel") not in {"experimental", "preview", "recommended"}):
        raise ValueError("Select one exact public Windows application and native target.")
    return value


def prepare(args):
    """Use the selected original shell; never rebuild the installer under test."""
    chosen = selected({"target": args.target, "version": args.version, "revision": args.revision,
                       "channel": args.channel})
    if getattr(args, "ordinary_entry_only", False):
        account.need(getattr(args, "current_account", False) and args.target == "windows-aarch64",
                     "Ordinary entry requires the existing signed-in hosted ARM account")
        account.need("CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ,
                     "Ordinary entry must not receive a model credential")
        chosen["ordinaryEntryOnly"] = True
        # Preserve the one-claim boundary even if input or capture is interrupted.
        # Installation follows only actual privacy completion and the same
        # guarded Explorer admission used by ordinary native entry; no model.
        account.evidence().mkdir(parents=True, exist_ok=True)
        with (account.evidence() / "inno-entry-preflight.json").open("x", encoding="utf-8") as claim:
            json.dump({"ok": False, "phase": "preflight-started",
                       "scope": "guarded privacy completion and same-account Explorer admission before installation; no model"}, claim)
        helper = None
        try:
            helper = load("inno_entry_preflight", ROOT / "tests/fixtures/windows_native_entry.py")
            preflight = helper.preflight(current_session=current_session,
                                         desktop_image=account.evidence() / "inno-entry-privacy-after.png")
            account.need(isinstance(preflight, dict)
                         and all(preflight.get(key) is True for key in (
                             "ok", "privacyScreenCompleted", "startupAndReceiptVerified",
                             "desktopAndShellVerified", "desktopInputVerified"))
                         and isinstance(preflight.get("explorerAdmission"), dict)
                         and preflight["explorerAdmission"].get("admitted") is True
                         and preflight["explorerAdmission"].get("inputStatus") == "sent",
                         "Privacy completion and ordinary Explorer admission must be confirmed before installation")
            account.windows_root_has("0" * 40)  # Read capability only; membership is irrelevant.
            preflight["certificateStoreReadable"] = True
        except BaseException as error:
            report = {"ok": False, **failure(error),
                      "scope": "guarded privacy completion and same-account Explorer admission before installation; no model"}
            try:
                diagnostics = helper.preflight_failure(error) if helper is not None else None
                if diagnostics is not None:
                    report["helperDiagnostics"] = diagnostics
            except Exception:
                pass  # Optional fixed diagnostics must not mask the original refusal.
            account.save("inno-entry-preflight.json", report)
            raise
        account.save("inno-entry-preflight.json", preflight)
    expected = INSTALLERS[args.target]
    stage, exchange = account.folders()
    stage.mkdir(exist_ok=False)
    exchange.mkdir(exist_ok=False)
    for name in (SELF, *account.FILES, "tests/fixtures/consumer_api_model.py", "amplifier_web/update_diagnostics.py",
                 "tests/fixtures/windows_native_entry.py"):
        destination = stage / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, destination)
    bootstrap = stage / "amplifier-unified-bootstrap.pyz"
    original = Path(args.original) / "online-bootstrap"
    content = (original / "amplifier-unified-bootstrap.pyz").read_bytes()
    account.need(len(content) <= 1024 * 1024 and hashlib.sha256(content).hexdigest() == expected["bootstrapSha256"],
                 "The original public bootstrap differs from its selected digest")
    bootstrap.write_bytes(content)
    compiled = json.loads((original / (args.target + "-receipt.json")).read_bytes())
    installer = stage / f"AmplifierSetup-{expected['version']}-{args.target}.exe"
    source = original / installer.name
    account.need(sha(source) == compiled.get("sha256") == expected["sha256"],
                 "Use the retained original installer, never a replacement build")
    account.need(compiled.get("kind") == "windows-inno-online-bootstrap"
                 and compiled.get("version") == expected["version"] and compiled.get("compiled") is True
                 and compiled.get("target") == args.target and compiled.get("source") == expected["source"]
                 and compiled.get("bootstrapSha256") == expected["bootstrapSha256"]
                 and compiled.get("nativeInstallQualified") is False,
                 "The selected original shell receipt changed")
    if "desktop" in expected:
        account.need(compiled.get("desktop") == expected["desktop"]
                     and compiled.get("webview2", {}).get("sha256") == expected["webview2Sha256"]
                     and compiled["webview2"].get("signature") == "Valid"
                     and compiled["webview2"].get("publisher") ==
                         "CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US",
                     "The original combined native or WebView2 selection changed")
    shutil.copyfile(source, installer)
    compiled = {**compiled, "file": str(installer)}
    account.need(sha(installer) == compiled["sha256"], "The retained installer changed")
    prepared = {**chosen, "stage": str(stage), "exchange": str(exchange), "python": sys.executable,
                "installer": str(installer), "installerSha256": compiled["sha256"],
                "bootstrapSource": expected["source"], "bootstrapSha256": expected["bootstrapSha256"],
                "desktop": expected.get("desktop"),
                "fixtureSource": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                                         text=True).strip()}
    (stage / "prepared.json").write_text(json.dumps(prepared), encoding="utf-8")
    account.save("prepared.json", prepared)
    account.save("inno-compiled.json", compiled)
    return prepare_current(prepared) if getattr(args, "current_account", False) else True


def current_folder():
    """Normal user storage, independent of the hosted runner's work volume."""
    run, attempt = (os.environ.get(name, "") for name in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT"))
    account.need(all(re.fullmatch(r"[1-9][0-9]*", value) for value in (run, attempt)),
                 "Use one exact hosted run and attempt")
    base = account.installation_folder().parent
    account.need(base.is_absolute(), "Use the normal absolute current-user local folder")
    return base / "Temp" / ("amplifier-inno-" + run + "-" + attempt)


def current_private(stage, *, create=False):
    files = load("inno_private_files", Path(stage) / "amplifier_web/windows_files.py")
    root = current_folder()
    return files.directory(root, owned_root=root, create=create)


def current_token():
    account.require_disposable_runner()
    token = account.token_facts()
    account.need(token.get("logonType") in (2, 10) and type(token.get("desktopSession")) is int
                 and token["desktopSession"] > 0 and isinstance(token.get("sid"), str)
                 and token["sid"].startswith("S-1-5-21-"), "Use the current interactive hosted account")
    return token


def current_session():
    """One bounded observation of this account's session, without retaining its name."""
    token = current_token()
    sid, session = token["sid"], token["desktopSession"]
    name = account.sid_name(sid)
    account.need(isinstance(name, str) and bool(name), "The current account name could not be confirmed")
    resolved = account.account_sid(name)
    account.need(resolved is not None and account.sid_text(resolved) == sid,
                 "The current account name does not identify its token")
    try:
        observed = account.session_of(name, tries=1)
    except Exception:
        observed = None  # A missing or unreadable listing is unknown, never an active-session claim.
    after = current_token()
    resolved = account.account_sid(name)
    account.need(after["sid"] == sid and after["desktopSession"] == session
                 and resolved is not None and account.sid_text(resolved) == sid,
                 "The current account or session changed during observation")
    state = "unknown"
    if observed is not None:
        observed_session, observed_state = observed
        account.need(type(observed_session) is int and observed_session == session,
                     "The listed session does not identify the current token")
        state = {"active": "active", "disc": "disconnected", "conn": "other", "connq": "other",
                 "listen": "other", "idle": "other", "down": "other", "init": "other",
                 "reset": "other", "shadow": "other"}.get(
                     observed_state.casefold() if isinstance(observed_state, str) else "", "unknown")
    return {"session": session, "accountSid": sid, "state": state}


def current_tasks(sid):
    return ["AmplifierUnified-" + sid, "AmplifierUnifiedLauncher-" + sid]


def current_empty(prepared):
    """Fresh-state guard, also repeated immediately before installer admission."""
    token, root = current_token(), account.installation_folder()
    account.need((Path(prepared["stage"]), Path(prepared["exchange"])) == account.folders()
                 and root.is_absolute(), "Use this run's prepared folders and normal installation root")
    account.need(prepared["target"] == "windows-aarch64" and sysconfig.get_platform() == "win-arm64",
                 "The current-account trial is native Windows ARM only")
    account.need(not any(os.environ.get(name) for name in ("AMPLIFIER_WEB_HOME", "AMPLIFIER_HOME")),
                 "The hosted account already selects application data")
    account.need(not any(os.path.lexists(path) for path in
                 (root, Path.home() / ".amplifier", Path.home() / ".amplifier-unified")),
                 "The hosted account already has installation or data folders")
    account.need(not any(account.task("state", name)["exists"] for name in current_tasks(token["sid"])),
                 "The hosted account already has an Amplifier task")
    account.need(account.saved("ownership.json") is None, "Never mix current and created account custody")
    if prepared.get("ordinaryEntryOnly") is True:
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        account.need(local.is_absolute() and not os.path.lexists(local / "Microsoft/Amplifier for Windows"),
                     "Ordinary entry must not adopt an existing native app profile")
    return token, root


def current_fresh(prepared):
    """Exercise native private custody during preparation, before the key step."""
    token, root = current_empty(prepared)
    stage = Path(prepared["stage"])
    account.need(not os.path.lexists(current_folder()), "Never replay current-account admission")
    identity = {"schemaVersion": 1, "token": token, "root": str(root), "fresh": True,
                "privateRoot": str(current_folder()),
                "selection": current_selection(prepared)}
    with current_private(stage, create=True) as private:
        private.publish_private("identity.json", json.dumps(identity).encode())
        probe = b'current-account-private-admission\n'
        private.publish_private("probe.json", probe)
        account.need(private.read_private("probe.json", limit=64 * 1024) == probe,
                     "The native private-file admission probe changed")
        private.remove_private("probe.json", hashlib.sha256(probe).hexdigest())
    return identity


def prepare_current(prepared):
    report = {"ok": False, "scope": "native private custody only; no API credential or installer"}
    try:
        report["privateRoot"] = str(current_folder())
        report["identity"] = current_fresh(prepared)
        report.update(ok=True, privateFileRoundTrip=True)
    except BaseException as error:
        report.update(failure(error))
    account.save("inno-admission.json", report)
    return report["ok"]


def current_identity(stage, prepared):
    account.need((Path(prepared["stage"]), Path(prepared["exchange"])) == account.folders()
                 and Path(stage) == Path(prepared["stage"]), "The prepared folders changed")
    with current_private(stage) as private:
        identity = json.loads(private.read_private("identity.json", limit=64 * 1024))
    account.need(identity == {"schemaVersion": 1, "token": current_token(),
                 "root": str(account.installation_folder()), "fresh": True,
                 "privateRoot": str(current_folder()),
                 "selection": current_selection(prepared)},
                 "The admitted hosted account, session or selection changed")
    return identity


def current_selection(prepared):
    value = {key: prepared[key] for key in ("target", "version", "revision", "channel")}
    if "ordinaryEntryOnly" in prepared:
        account.need(prepared["ordinaryEntryOnly"] is True, "Invalid ordinary-entry scope")
        value["ordinaryEntryOnly"] = True
    return value


def remove_current_secret(stage):
    if not os.path.lexists(current_folder()):
        return
    with current_private(stage) as private:
        try:
            raw = private.read_private("connection.json", limit=64 * 1024)
        except FileNotFoundError:
            return
        private.remove_private("connection.json", hashlib.sha256(raw).hexdigest())


def current_child(prepared, program, phase, *, timeout):
    """Same phases, in the existing signed-in session; no RDP or helper task."""
    stage, exchange = Path(prepared["stage"]), Path(prepared["exchange"])
    current_identity(stage, prepared)
    try:
        result = subprocess.run([str(program), "-I", "-B", str(stage / SELF), "current",
                                 "--stage", str(stage), "--exchange", str(exchange), "--phase", phase],
                                capture_output=True, timeout=timeout + 60)
    finally:
        value = account.read_json(exchange / (phase + ".json"))
        if value is not None:
            name = "inno-cleanup-child.json" if phase == "cleanup" else "inno-" + phase + ".json"
            account.save(name, value)
        names = (("native-checks", "native-selection", "native-workspace-launch") if phase == "native" else
                 ("ordinary-entry-ui", "ordinary-entry-selection") if phase == "ordinary-entry" else
                 (phase + "-native-background", phase + "-native-quit")
                 if phase in {"seed", "retained", "cleanup"} else ())
        for name in names:
            native = account.read_json(exchange / (name + ".json"))
            if native is not None:
                account.save("inno-" + name + ".json", native)
        if phase in {"fresh", "repair"}:
            diagnostic = account.read_json(exchange / (phase + "-install-diagnostic.json"))
            if diagnostic is not None:
                account.save("inno-" + phase + "-install-diagnostic.json", diagnostic)
    account.need(result.returncode == 0 and value and value.get("finished") and value.get("ok"),
                 "The original current-account phase did not complete; no replay")
    return value


def run_current(*, ordinary_entry_only=False):
    if ordinary_entry_only:
        account.need("CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ,
                     "Ordinary entry must not receive a model credential")
        key = None
    else:
        key = os.environ.pop("CONSUMER_QUALIFICATION_OPENAI_API_KEY", None)
        account.need(bool(key), "The scoped real-model credential is required")
    prepared = selected(account.saved("prepared.json"))
    account.need(prepared.get("ordinaryEntryOnly", False) is ordinary_entry_only,
                 "The prepared current-account scope changed")
    stage = Path(prepared["stage"])
    report = {"schemaVersion": 1, "ok": False, "selection": prepared,
              "scope": "existing signed-in hosted account; not standard-user acceptance",
              "installerMode": "Inno /SILENT, visible progress; wizard interaction not tested",
              "browserScope": "not opened; installed ARM native self-tests use synthetic pages",
              "nativeScope": "installed ARM/WebView2/header/zoom; exact background shell and normal Quit; native sign-in unmeasured",
              "modelScope": "real OpenAI API, one fresh and one retained-chat nonce"}
    if ordinary_entry_only:
        report.update(browserScope="visible installed native workspace; UI authentication unmeasured",
                      nativeScope="prepared trusted host; verified native-process absence or exact registered background shell; first visible Explorer entry and one same-process/window reopen",
                      modelScope="not run; no model credential", documentLifetimeMeasured=False,
                      draftContinuityTested=False, standardUserQualified=False)
    try:
        report["identity"] = current_identity(stage, prepared)
        if ordinary_entry_only:
            account.need(not os.path.lexists(current_folder() / "connection.json"),
                         "Ordinary entry must not adopt a saved model credential")
        current_empty(prepared)
        report["platform"] = {"build": sys.getwindowsversion().build,
                              "productType": sys.getwindowsversion().product_type}
        if not ordinary_entry_only:
            with current_private(stage) as private:
                private.publish_private("connection.json", json.dumps(
                    {"apiKey": key, "baseUrl": api.ENDPOINT, "model": api.MODEL}).encode())
        del key
        for phase in phases(prepared):
            report["phase"] = phase
            account.save("inno-result.json", report)
            program = prepared["python"] if phase in {"fresh", "repair"} else report["fresh"]["python"]
            # Entry includes host start/health/trust before the finite ordinary
            # UI sequence. Its bounds follow the installed owners, not the
            # independent synthetic workspace check's 180-second deadline.
            report[phase] = current_child(prepared, program, phase,
                timeout=20 * 60 if phase in {"fresh", "repair"} else NATIVE_PHASE_TIMEOUT if phase == "native"
                else 25 * 60 if phase == "ordinary-entry" else 10 * 60)
            if phase == "seed":
                remove_current_secret(stage)
        report["ok"] = True
    except BaseException as error:
        report.update(failure(error))
    finally:
        try:
            if "identity" in report:
                current_identity(stage, prepared)
                if not ordinary_entry_only:
                    remove_current_secret(stage)
        except BaseException as error:
            report.update(ok=False, credentialCleanup=failure(error))
        report["privateCredentialRemoved"] = not os.path.lexists(current_folder() / "connection.json")
        report["ok"] = report["ok"] and report["privateCredentialRemoved"]
        account.save("inno-result.json", report)
    return report["ok"]


def run(*, account_only=False):
    # Pop before any child starts. The user receives one protected file, never
    # a key in task arguments, subprocess environment or uploaded evidence.
    key = os.environ.pop("CONSUMER_QUALIFICATION_OPENAI_API_KEY", None)
    if account_only:
        account.need(key is None, "The account-only diagnostic must not receive a model credential")
    else:
        account.need(bool(key), "The scoped real-model credential is required")
    prepared = selected(account.saved("prepared.json"))
    report = {"schemaVersion": 1, "ok": False, "selection": prepared,
              "installerMode": "Inno /SILENT, visible progress; wizard interaction not tested",
              "browserScope": "normal browser-open acknowledgment; rendered UI not asserted",
              "modelScope": "real OpenAI API, one fresh and one retained-chat nonce"}
    if INSTALLERS[prepared["target"]].get("desktop"):
        report.update(browserScope="not opened; installed ARM native self-tests use synthetic pages",
                      nativeScope="installed ARM/WebView2/header/zoom; no normal tray entry or real-account native sign-in")
    if account_only:
        report.update(scope="account-sign-in-only", installerMode="not run", browserScope="not run",
                      modelScope="not run", installerQualified=False)
    stage, exchange = Path(prepared["stage"]), Path(prepared["exchange"])
    secret = stage / "connection.json"
    viewer = None
    try:
        if account_only:
            report["signInEnvironment"] = account.sign_in_environment()
        name, password, sid, viewer, session = account.create_signed_in_account(prepared, report)
        del password
        report["desktopSession"] = session
        if not account_only:
            # Stage inherits only Administrators/System write and this user's read.
            secret.write_text(json.dumps({"apiKey": key, "baseUrl": api.ENDPOINT, "model": api.MODEL}), encoding="utf-8")
            del key
            report["platform"] = {"build": sys.getwindowsversion().build,
                                  "productType": sys.getwindowsversion().product_type}
            for phase in phases(prepared):
                program = prepared["python"] if phase in {"fresh", "repair"} else report["fresh"]["python"]
                limit = 20 * 60 if phase in {"fresh", "repair"} else NATIVE_PHASE_TIMEOUT if phase == "native" else 10 * 60
                value = account.in_session(sid, program, phase, stage, exchange, timeout=limit, fixture=SELF)
                report[phase] = value
                account.save("inno-result.json", report)
                account.need(value.get("ok") is True, "The actual Inno " + phase + " phase failed")
                if phase == "seed":
                    secret.unlink()
        report["ok"] = True
    except BaseException as error:
        report.update(failure(error))
    finally:
        secret.unlink(missing_ok=True)
        report["privateCredentialRemoved"] = not secret.exists()
        account.save("inno-result.json", report)
        owned = account.saved("ownership.json")
        if owned:
            account.sign_out(owned["user"], viewer)
    print(json.dumps({"ok": report["ok"], "privateCredentialRemoved": report["privateCredentialRemoved"]}))
    return report["ok"]


def admit(stage, exchange, phase):
    raw, owner, changeable = account.read_protected(stage / "account.json")
    identity, token = json.loads(raw), account.token_facts()
    account.admit_standard(identity, token, owner,
        changeable or account.read_protected(stage, folder=True)[2])
    account.need(account.standard_token(token, identity), "Use the owned standard user's desktop")
    with (exchange / (phase + ".started")).open("x") as marker:
        marker.write(str(os.getpid()))
    return identity


def phases(prepared):
    if prepared.get("ordinaryEntryOnly") is True:
        return ("fresh", "ordinary-entry")
    return (("fresh", "seed", "repair", "retained", "native")
            if INSTALLERS[prepared["target"]].get("desktop") else ("fresh", "seed", "repair", "retained"))


class NativeProcessesPresent(AssertionError):
    """Aggregate references require exact observation before any normal Quit."""


def native_absent(root):
    from amplifier_web.application_retention import process_references
    if process_references([str(root / "bin/desktop")]):
        raise NativeProcessesPresent("An installed native process remains; repair and uninstall are held")


def native_selection(root, prepared, *, evidence=None):
    from amplifier_web import windows_consumer_desktop as desktop
    from amplifier_web.windows_uninstall import COMPLETE
    expected = INSTALLERS[prepared["target"]]["desktop"]
    # Presence is diagnostic only. The installed canonical private reader still
    # validates the selection, then verified() checks its full native inventory.
    report = {"expected": expected, "completionPresent": os.path.lexists(root / COMPLETE),
              "manifestPresent": os.path.lexists(root / "bin/desktop/client-manifest.json"),
              "readCompleted": False, "ownerInInstalledPayload": False}
    try:
        owner = Path(desktop.__file__).resolve(strict=True)
        relative = owner.relative_to(root.resolve(strict=True))
        report["ownerInInstalledPayload"] = relative == Path("host/python/Lib/site-packages/amplifier_web/windows_consumer_desktop.py")
        account.need(report["ownerInInstalledPayload"], "Use the installed native selection owner")
        version = metadata.version("amplifier-unified")
        report["owner"] = {"relativePath": relative.as_posix(), "sha256": sha(owner),
                           "applicationVersion": version if re.fullmatch(r"\d+\.\d+\.\d+", version) else "unrecognized"}
        observed = desktop.installed(root)
        report.update(readCompleted=True, observed=observed)
    except BaseException as error:
        report["errorType"] = type(error).__name__
        raise
    finally:
        if evidence is not None:
            evidence.write_text(json.dumps(report), encoding="utf-8")
    account.need(observed == expected, "The installed native selection changed")
    desktop.verified(root, expected)
    return expected


def native_before_repair(root):
    # Repair uses runner Python so no installation file is executing when Inno
    # replaces it. Let the installed owner inspect its processes, then exit.
    # Derive the searched path inside the child: its own command line is read.
    result = subprocess.run([str(root / "host/python/python.exe"), "-I", "-B", "-c",
        "import sys; from pathlib import Path; from amplifier_web.application_retention import process_references; "
        "sys.exit(1 if process_references([str(Path(sys.argv[1]) / 'bin' / 'desktop')]) else 0)", str(root)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    account.need(result.returncode == 0, "Native process absence was not verified before repair")


def workspace_timeout(path, source):
    """Retain one source-owned literal, never private exception or stack text."""
    if source != WORKSPACE_TIMEOUT_SOURCE:
        return {"status": "source-mismatch"}
    try:
        with path.open("rb") as stream:
            raw = stream.read(64 * 1024 + 1)
    except FileNotFoundError:
        return {"status": "missing"}
    except OSError:
        return {"status": "unreadable"}
    if len(raw) > 64 * 1024:
        return {"status": "too-large"}
    try:
        message = raw.decode("utf-8").replace("\r\n", "\n").partition("\n   at ")[0]
    except UnicodeError:
        return {"status": "invalid"}
    for literal in WORKSPACE_TIMEOUT_MESSAGES:
        if message == "System.TimeoutException: " + literal:
            return {"status": "recognized", "source": WORKSPACE_TIMEOUT_SOURCE, "condition": literal}
    return {"status": "unrecognized"}


def workspace_focus(value, source):
    """Project only the native check's typed first-activation observation."""
    invalid = {"status": "invalid"}
    if (not isinstance(source, str) or not re.fullmatch(r"[0-9a-f]{40}", source)
            or not isinstance(value, dict)
            or set(value) != {"phase", "activateReturned", "completion", "before", "immediate", "final"}
            or value["phase"] != "before-warm-native-activation"
            or value["completion"] not in ("active", "timeout", "exception")):
        return invalid
    if type(value["activateReturned"]) is not bool and not (
            value["activateReturned"] is None and value["completion"] == "exception"):
        return invalid
    for name in ("before", "immediate", "final"):
        snapshot = value[name]
        if snapshot is None and value["completion"] == "exception":
            continue
        if (not isinstance(snapshot, dict)
                or set(snapshot) != {"targetActive", "targetVisible", "targetMinimized", "foregroundRelation"}
                or any(type(snapshot[key]) is not bool for key in ("targetActive", "targetVisible", "targetMinimized"))
                or snapshot["foregroundRelation"] not in (
                    "none", "target", "other-owned-workspace", "other-owned-window", "other-process", "unknown")):
            return invalid
    return {"status": "read", "source": source, **value}


def native_result(path, required, *, source=None):
    """Project a bounded result even on failure; never publish native text logs."""
    try:
        with path.open("rb") as stream:
            raw = stream.read(64 * 1024 + 1)
    except FileNotFoundError:
        return {"resultStatus": "missing"}
    except OSError:
        return {"resultStatus": "unreadable"}
    if len(raw) > 64 * 1024:
        return {"resultStatus": "too-large"}
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        return {"resultStatus": "invalid"}
    if not isinstance(value, dict):
        return {"resultStatus": "invalid"}
    report = {key: value.get(key) if type(value.get(key)) is bool else None for key in required}
    report["resultStatus"] = "read"
    if path.name == "workspace.json" and "focusPrecondition" in value:
        report["focusPrecondition"] = workspace_focus(value["focusPrecondition"], source)
    if value.get("failureType") is not None:
        # WorkspaceChecks writes only the exception class. Unknown classes and
        # malformed values must not become an arbitrary diagnostic channel.
        kind = value["failureType"]
        report["failureType"] = kind if isinstance(kind, str) and kind in {
            "InvalidDataException", "TimeoutException", "InvalidOperationException",
            "IOException", "UnauthorizedAccessException", "COMException", "ArgumentException",
            "ArgumentOutOfRangeException", "ObjectDisposedException", "WebView2RuntimeNotFoundException",
        } else "unrecognized"
        if kind == "TimeoutException" and value.get("passed") is False and path.name == "workspace.json":
            report["timeoutCondition"] = workspace_timeout(path.with_name("workspace-failure.txt"), source)
    return report


def retained_native_validator(root):
    """Use the accepted reader as source only, never pretend it is installed."""
    root = Path(root).resolve(strict=True)
    account.need(subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
                 == RETAINED_NATIVE_SOURCE, "The canonical native reader source changed")
    account.need(not subprocess.check_output(["git", "status", "--porcelain", "--untracked-files=no"], cwd=root),
                 "The canonical native reader checkout changed")
    sys.path[:0] = [str(root), str(root / "scripts")]
    from amplifier_web import windows_consumer_desktop as desktop, application_retention
    import package_consumer_bootstrap as bootstrap
    import package_consumer_desktop as packaging
    import package_consumer_inno as inno
    for module in (desktop, application_retention):
        account.need(Path(module.__file__).resolve(strict=True) == root / "amplifier_web" / (module.__name__.split(".")[-1] + ".py"),
                     "The native reader must come from the selected source checkout")
    for module in (bootstrap, packaging, inno):
        account.need(Path(module.__file__).resolve(strict=True) == root / "scripts" / (module.__name__ + ".py"),
                     "The native composer and its helpers must come from the selected source checkout")
    return desktop, application_retention.process_references, inno._desktop


def retained_native_temp():
    helper = load("retained_native_paths", ROOT / "tests/fixtures/manual_app_handoff_native.py")
    return helper.canonical_temp()


def retained_native_original(selection):
    if selection == "production":
        return RETAINED_NATIVE_ORIGINAL
    account.need(selection == "focus-diagnostic", "Choose one closed native-only selection")
    chosen = RETAINED_FOCUS_ORIGINAL
    account.need(isinstance(chosen, dict) and type(chosen.get("artifactId")) is int and chosen["artifactId"] > 0
                 and isinstance(chosen.get("transportSha256"), str)
                 and re.fullmatch(r"[0-9a-f]{64}", chosen["transportSha256"]),
                 "The diagnostic original has not been bound to a verified artifact")
    return chosen


def retained_native_inputs(work, compose, *, github=None, native_selection="production"):
    """Compose the original native inventory through its pinned packaging owner."""
    chosen = retained_native_original(native_selection)
    sys.path.insert(0, str(ROOT / "scripts"))
    from consumer_release_handoff import Github, extract_artifact
    github = github or Github()
    repository, name = "bkrabach/amplifier-client-windows", "unsigned-windows-preview-arm64"
    item = github.json(f"repos/{repository}/actions/artifacts/{chosen['artifactId']}")
    account.need(item.get("id") == chosen["artifactId"] and item.get("expired") is False
                 and item.get("name") == name
                 and item.get("workflow_run", {}).get("id") == int(chosen["runId"])
                 and item.get("workflow_run", {}).get("head_sha") == chosen["source"]
                 and item.get("digest") == "sha256:" + chosen["transportSha256"],
                 "The retained native original changed or expired")
    original = work / "original"
    origin = github.artifact(repository, chosen, workflows=["build.yml"], name=name, destination=original)
    account.need(origin.get("artifactId") == chosen["artifactId"]
                 and origin.get("transportSha256") == chosen["transportSha256"],
                 "The acquired native original changed")
    archives = list(original.glob("*.zip"))
    account.need(len(archives) == 1, "Choose the one retained native archive")
    client = work / "native-client"
    extract_artifact(archives[0], client)
    manifest = original / "client-manifest.json"
    # Producer metadata is not the installed inventory. Use the same owner and
    # original prerequisite inputs as Inno composition, without compiling or
    # executing either Setup or WebView2.
    output = work / "composed"
    output.mkdir()
    expected = INSTALLERS["windows-aarch64"]
    selected, runtime = compose(client, manifest, original / "MicrosoftEdgeWebview2Setup.exe",
        original / "webview2-manifest.json", output, "windows-aarch64")
    desktop = expected["desktop"]
    if native_selection == "focus-diagnostic":
        # This is an observed composition of the pinned diagnostic original,
        # never a claim that its inventory was installed or previously qualified.
        account.need(isinstance(selected.get("manifestSha256"), str)
                     and re.fullmatch(r"[0-9a-f]{64}", selected["manifestSha256"]),
                     "The diagnostic composition has no valid inventory digest")
        desktop = {**desktop, "source": chosen["source"], "manifestSha256": selected["manifestSha256"]}
    account.need(selected == desktop and runtime.get("sha256") == expected["webview2Sha256"],
                 "The composed original native selection changed")
    return output / "native", origin, selected


def retained_workspace_command(command, *, cwd, timeout, observation):
    # The installed/account fixture does not need or copy this diagnostic helper.
    observer = load("inno_desktop_observation", Path(__file__).with_name("windows_desktop_observation.py"))
    return observer.run(command, cwd=cwd, timeout=timeout, observation=observation)


def run_retained_native(validator_root, receipt, *, github=None, native_selection="production"):
    """One synthetic ARM workspace check from retained bytes, without Setup."""
    receipt = Path(receipt)
    account.need(not os.path.lexists(receipt), "Never overwrite a native-only result")
    report = {"ok": False, "scope": "retained native ARM synthetic workspace only",
              "validatorSource": RETAINED_NATIVE_SOURCE,
              "validatorVerified": False,
              "setupExecuted": False, "modelCredentialUsed": False, "commands": []}
    work = results = native = None
    work_identity = result_identity = None
    references = desktop = None
    expected = INSTALLERS["windows-aarch64"]["desktop"]
    profile_before = set()
    try:
        chosen = retained_native_original(native_selection)
        report.update(original=dict(chosen), nativeSelection=native_selection,
                      inventoryBasis="observed diagnostic composition" if native_selection == "focus-diagnostic"
                      else "exact production installer selection")
        account.need(sys.platform == "win32" and sysconfig.get_platform() == "win-arm64"
                     and sys.version_info[:2] == (3, 13)
                     and os.environ.get("GITHUB_ACTIONS") == "true"
                     and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted",
                     "Use the existing native ARM disposable hosted runner")
        account.need("CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ,
                     "The native-only check must not receive a model credential")
        token = account.token_facts()
        account.need(token.get("logonType") in (2, 10) and type(token.get("desktopSession")) is int
                     and token["desktopSession"] > 0, "Use the existing interactive hosted account")
        desktop, references, compose = retained_native_validator(validator_root)
        report["validatorVerified"] = True
        canonical = retained_native_temp()
        profile_before = set(canonical.glob("Amplifier-workspace-check-*"))
        results = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/Amplifier for Windows Preview/native-checks"
        account.need(not os.path.lexists(results), "Never reuse earlier native-check output")
        work = Path(tempfile.mkdtemp(prefix="amplifier-retained-native-", dir=canonical))
        work_identity = (work.stat().st_dev, work.stat().st_ino)
        report["phase"] = "original-native"
        native, report["acquisition"], observed = retained_native_inputs(
            work, compose, github=github, native_selection=native_selection)
        if native_selection == "focus-diagnostic":
            expected = observed
            report["observedDiagnosticSelection"] = dict(observed)
        os.environ.pop("GH_TOKEN", None)
        os.environ.pop("GITHUB_TOKEN", None)
        report["phase"] = "canonical-inventory"
        selection, _, _ = desktop.source_info(native, expected["manifestSha256"], expected["target"])
        account.need(selection == expected, "The retained native selection changed")
        report["selection"] = selection
        account.need(not references([str(native)]), "A retained native process is already running")
        executable = native / "Amplifier.exe"
        with executable.open("rb") as stream:
            header = stream.read(64)
            account.need(len(header) == 64 and header[:2] == b"MZ", "The retained native PE header is missing")
            offset = int.from_bytes(header[60:64], "little")
            account.need(64 <= offset < 1024 * 1024, "The retained native PE header is not bounded")
            stream.seek(offset)
            account.need(stream.read(6) == b"PE\x00\x00\x64\xaa", "The retained executable is not ARM64")
        results.mkdir(parents=True, exist_ok=False)
        result_identity = (results.stat().st_dev, results.stat().st_ino)
        required = ("passed", "realWebView2", "serverStopped", "windowsClosed",
                    "privateProfileRemoved", "integratedHeader", "realZoom")
        for argument, limit in (("--webview2-status", 30), ("--workspace-self-test", 180)):
            report["phase"] = argument
            try:
                if argument == "--workspace-self-test":
                    report["desktopObservation"] = {}
                    result = retained_workspace_command([str(executable), argument], cwd=native,
                        timeout=limit, observation=report["desktopObservation"])
                else:
                    result = subprocess.run([str(executable), argument], cwd=native,
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=limit)
                report["commands"].append({"argument": argument, "exitCode": result.returncode, "exited": True})
            finally:
                if argument == "--workspace-self-test":
                    report["workspace"] = native_result(results / "workspace.json", required, source=expected["source"])
            account.need(result.returncode == 0, "The retained native workspace did not succeed")
        account.need(all(report["workspace"].get(key) is True for key in required),
                     "The native workspace or its cleanup is incomplete")
        report["ok"] = True
    except BaseException as error:
        report["error"] = failure(error)
    finally:
        os.environ.pop("GH_TOKEN", None)
        os.environ.pop("GITHUB_TOKEN", None)
        cleanup = report["cleanup"] = {"resultDirectoryOwned": result_identity is not None,
                                        "artifactWorkspaceOwned": work_identity is not None}
        try:
            absent = native is None or not references([str(native)])
            cleanup["nativeProcessesAbsent"] = absent
            if native is not None:
                selection, _, _ = desktop.source_info(native, expected["manifestSha256"], expected["target"])
                report["inventoryUnchanged"] = selection == expected
                account.need(report["inventoryUnchanged"], "The retained native inventory changed")
            cleanup["newPrivateProfilesAbsent"] = work is None or set(work.parent.glob("Amplifier-workspace-check-*")) <= profile_before
            account.need(absent, "A retained native process remains; preserve its files")
            for path, identity, key in ((results, result_identity, "resultDirectoryRemoved"),
                                        (work, work_identity, "artifactWorkspaceRemoved")):
                if identity is not None:
                    info = path.lstat()
                    account.need(not path.is_symlink() and (info.st_dev, info.st_ino) == identity,
                                 "An owned native-check directory changed; preserve it")
                    shutil.rmtree(path)
                cleanup[key] = identity is None or not os.path.lexists(path)
        except BaseException as error:
            cleanup["error"] = failure(error)
        report["ok"] = report["ok"] and all(cleanup.get(key) is True for key in (
            "nativeProcessesAbsent", "newPrivateProfilesAbsent", "resultDirectoryRemoved", "artifactWorkspaceRemoved"))
        receipt.parent.mkdir(parents=True, exist_ok=True)
        with receipt.open("x", encoding="utf-8") as stream:
            json.dump(report, stream)
    return report


def native_checks(root, prepared, exchange):
    """Run the installed ARM app's own finite tests, never its normal tray entry."""
    account.need(sysconfig.get_platform() == "win-arm64", "Native checks require the installed ARM interpreter")
    selected_desktop = native_selection(root, prepared, evidence=exchange / "native-selection.json")
    native_absent(root)
    executable = root / "bin/desktop/Amplifier.exe"
    with executable.open("rb") as stream:
        header = stream.read(64)
        account.need(len(header) == 64 and header[:2] == b"MZ", "The native executable has no PE header")
        offset = int.from_bytes(header[60:64], "little")
        account.need(64 <= offset < 1024 * 1024, "The native PE header is not bounded")
        stream.seek(offset)
        account.need(stream.read(6) == b"PE\x00\x00\x64\xaa", "The installed executable is not ARM64")
    results = Path(os.environ["LOCALAPPDATA"]) / "Microsoft/Amplifier for Windows Preview/native-checks"
    account.need(not os.path.lexists(results), "Never reuse earlier native-check output")
    report = {"ok": False, "desktop": selected_desktop, "machine": "ARM64", "commands": []}
    path = exchange / "native-checks.json"
    receipts = {
        "--self-test": ("result.json", "rendering", ("passed", "credentialRoundTrip")),
        "--workspace-self-test": ("workspace.json", "workspace", ("passed", "realWebView2", "serverStopped",
            "windowsClosed", "privateProfileRemoved", "integratedHeader", "realZoom")),
    }
    try:
        for argument, limit in (("--webview2-status", 30), ("--self-test", 60), ("--workspace-self-test", 180)):
            report["phase"] = argument
            path.write_text(json.dumps(report), encoding="utf-8")
            try:
                if argument == "--workspace-self-test":
                    entry = load("inno_workspace_entry", Path(__file__).with_name("windows_native_entry.py"))
                    launch = entry.workspace_self_test(ordinary_shortcut(root)[0], executable,
                        account.token_facts()["desktopSession"], exchange / "native-workspace-launch.json")
                    report["workspaceLaunch"] = {key: launch.get(key) for key in
                        ("ok", "exited", "exitCode", "shortcutRemoved", "helperTimedOut", "outcome")}
                    if launch.get("exited") is True:
                        report["commands"].append({"argument": argument, "exitCode": launch["exitCode"], "exited": True})
                    account.need(launch.get("ok") is True, "The installed native self-test did not succeed through foreground entry")
                    returncode = launch["exitCode"]
                else:
                    result = subprocess.run([str(executable), argument], cwd=executable.parent,
                                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=limit)
                    returncode = result.returncode
                    report["commands"].append({"argument": argument, "exitCode": returncode, "exited": True})
            finally:
                if argument in receipts:
                    name, key, required = receipts[argument]
                    report[key] = native_result(results / name, required, source=selected_desktop["source"])
            account.need(returncode == 0, "The installed native self-test did not succeed")
            if argument in receipts:
                account.need(report[key]["resultStatus"] == "read", "Missing bounded native result")
                account.need(all(report[key].get(field) is True for field in required),
                             "Native checks or their cleanup are incomplete")
        report["ok"] = True
    except BaseException as error:
        report.update(failure(error))
        raise
    finally:
        try:
            native_absent(root)
            report["nativeProcessesAbsent"] = True
        except BaseException as error:
            report.update(ok=False, nativeProcessesAbsent=False, cleanup=failure(error))
            raise
        finally:
            path.write_text(json.dumps(report), encoding="utf-8")
    return report


def inno_log_marker(line):
    """Consume setup.iss's closed markers, never a substring of child output."""
    line = re.sub(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} {2,}", "", line, count=1)
    if len(line) > 384:
        return None
    parts = line.split("|")
    if len(parts) != 5:
        return None
    if parts[0] == "AmplifierSetupFailure":
        _, phase, error, code, location = parts
        if (phase not in {"validate", "resolve", "prepare", "discover", "install", "result-write"}
                or error not in diagnostics.ERROR_TYPES | {"-"}
                or code not in {*errno.errorcode.values(), "-"}
                or location != "-" and not diagnostics.failure_location(location)):
            return None
        return {"bootstrapFailure": {"failurePhase": phase, **{
            key: value for key, value in (("errorType", error), ("osError", code), ("failureLocation", location))
            if value != "-"}}}
    if parts[0] == "AmplifierSetupWrapper":
        _, phase, started, code, capture = parts
        if (phase not in {"prepare-python", "prepare-webview", "bootstrap"}
                or started not in {"0", "1"} or capture not in {"0", "1"}
                or not re.fullmatch(r"0|-?[1-9][0-9]{0,9}", code)):
            return None
        exit_code = int(code)
        if not -(2**31) <= exit_code < 2**31:
            return None
        return {"wrapper": {"phase": phase, "started": started == "1",
                            "exitCode": exit_code, "captureError": capture == "1"}}
    return None


def inno_log_facts(raw):
    """Inno's log is not a result API. Export only known labels and numbers."""
    account.need(len(raw) <= 1024 * 1024, "The private installer log exceeded its read boundary")
    text = raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig", errors="strict")
    stages = {
        "Setup could not prepare its interpreter folder.": "interpreter-folder",
        "The interpreter download did not contain its archive.": "interpreter-archive",
        "The interpreter download has an unexpected archive layout.": "interpreter-layout",
        "Setup could not check the Amplifier window runtime.": "webview2-check",
        "Microsoft Edge WebView2 could not finish installing. Check your connection and run Setup again.": "webview2-install",
        "Microsoft Edge WebView2 is not ready. Run Setup again after its installation finishes.": "webview2-readiness",
        "Amplifier setup did not complete.": "bootstrap-result",
        "Setup did not return a result. Check its saved operation before trying again.": "backend-response-missing",
        "Setup could not confirm its result. Check its saved operation before trying again.": "backend-response-invalid",
        "Setup could not finish. Check the connection and any saved installation result before trying again.": "bootstrap-unspecified",
    }
    events, markers, limited, duplicate = [], {}, False, False
    for line in text.splitlines():
        marker = inno_log_marker(line)
        if marker:
            key, value = next(iter(marker.items()))
            if key in markers:
                duplicate = True
            else:
                # Keep the first closed report even if earlier legacy numeric
                # facts fill their separate bound. Neither is an acceptance.
                markers[key] = value
        facts = [{"reportedStage": value} for key, value in stages.items() if key in line]
        for key, pattern in (
                ("processExitCode", r"\bProcess exit code: (-?[0-9]{1,10})\b"),
                ("winError", r"\[WinError ([0-9]{1,10})\]"),
                ("errno", r"\[Errno ([0-9]{1,10})\]"),
                ("hresult", r"\bHRESULT(?:\s*[:=]\s*|\s+)(0x[0-9A-Fa-f]{8})\b")):
            for match in re.finditer(pattern, line):
                value = int(match[1], 16 if key == "hresult" else 10)
                if -(2**31) <= value < 2**32:
                    facts.append({key: value})
        for value in facts:
            if len(events) < 32:
                events.append(value)
            else:
                limited = True
    return {"status": "recognized-facts" if events or markers else "unclassified",
            "events": events, "limited": limited, **markers, **({"duplicateMarkers": True} if duplicate else {})}


def retained_install_failures(stage, root):
    """Read existing closed failure records; never requests or local-only details."""
    report = {"status": "absent", "records": [], "scope": "retained records; not attributed to this attempt"}
    try:
        files = load("inno_failure_files", Path(stage) / "amplifier_web/windows_files.py")
        with files.directory(root / "temp", owned_root=root, create=False) as private:
            with os.scandir(root / "temp") as entries:
                for index, entry in enumerate(entries):
                    if index == 64:
                        report["status"] = "bounded"
                        break
                    match = re.fullmatch(r"online-([a-f0-9]{32})-(fresh|legacy|maintenance|finish)-failure\.json", entry.name)
                    if not match:
                        continue
                    raw = private.read_private(entry.name, limit=64 * 1024)
                    value = json.loads(raw)
                    operation, phase = match.groups()
                    account.need(isinstance(value, dict) and value.get("schemaVersion") == 1
                        and value.get("operation") == operation and value.get("phase") == phase
                        and value.get("status") == "unknown"
                        and isinstance(value.get("requestSha256"), str)
                        and re.fullmatch("[a-f0-9]{64}", value["requestSha256"]), "The saved failure shape changed")
                    error, safe = value.get("error"), {}
                    if isinstance(error, dict):
                        if isinstance(error.get("errorType"), str) and error["errorType"] in diagnostics.ERROR_TYPES:
                            safe["errorType"] = error["errorType"]
                        if error.get("osError") in errno.errorcode.values():
                            safe["osError"] = error["osError"]
                        if diagnostics.failure_location(error.get("failureLocation")):
                            safe["failureLocation"] = error["failureLocation"]
                    facts = value.get("facts")
                    attempts = diagnostics.command_attempts([facts])
                    if isinstance(facts, dict):
                        attempts.extend(diagnostics.command_attempts(facts.get("commandAttempts")))
                    report["records"].append({"operation": operation, "phase": phase, "error": safe,
                        "commandAttempts": attempts, "sha256": hashlib.sha256(raw).hexdigest()})
                    report["status"] = "observed"
    except FileNotFoundError:
        # Missing records are expected when bootstrap failed before its child request.
        report["status"] = "missing-during-read" if report["records"] else "absent"
    except Exception as error:
        report.update(status="unavailable", error=diagnostics.exception_facts(error))
    return report


def install_diagnostic(stage, root, phase, report):
    """Raw log stays private and is removed by its exact checked bytes."""
    report["retainedFailures"] = retained_install_failures(stage, root)
    log = {"status": "unavailable", "removed": False}
    try:
        with current_private(stage) as private:
            try:
                raw = private.read_private(phase + "-inno.log", limit=1024 * 1024)
            except FileNotFoundError:
                report["privateLog"] = {"status": "absent", "removed": True}
                return
            digest = hashlib.sha256(raw).hexdigest()
            log.update(bytes=len(raw), sha256=digest)
            try:
                log.update(inno_log_facts(raw))
            finally:
                private.remove_private(phase + "-inno.log", digest)
                log["removed"] = True
    except Exception as error:
        log.update(status="unavailable", error=diagnostics.exception_facts(error))
    report["privateLog"] = log


def install(stage, exchange, phase, prepared, *, current_account=False):
    root = account.installation_folder()
    account.need(root.exists() == (phase == "repair"), "The actual installation state changed")
    executable = Path(prepared["installer"])
    account.need(sha(executable) == prepared["installerSha256"], "The selected installer changed")
    channel = prepared.get("channel")
    account.need(channel in {"experimental", "preview", "recommended"}, "Select an explicit release channel")
    if phase == "repair" and INSTALLERS[prepared["target"]].get("desktop"):
        for previous in ("fresh", "seed"):
            checked = account.read_json(exchange / (previous + ".json"))
            account.need(checked and checked.get("finished") is True and checked.get("ok") is True,
                         "The same-run fresh and seed phases must finish before repair")
        native_before_repair(root)
    started = time.monotonic()
    # Actual unchanged EXE, downloads and bootstrap. NOSTART isolates install
    # from the separately observed ordinary start, trust and model request.
    python = root / "host/python/python.exe"
    command = [str(executable), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART",
               "/NOOPEN", "/NOSTART", "/CHANNEL=" + channel]
    report = {"phase": phase, "boundary": "before-launch", "exitCode": None, "pythonPresent": False, "privateLogCreated": False,
              "scope": "safe diagnostic facts only; not installed application acceptance"}
    diagnosed = False
    try:
        if current_account:
            with current_private(stage) as private:
                private.publish_private(phase + "-inno.log", b"")
            report["privateLogCreated"] = True
            command.append("/LOG=" + str(current_folder() / (phase + "-inno.log")))
        report["boundary"] = "installer-running"
        result = subprocess.run(command, timeout=20 * 60, capture_output=True)
        report.update(boundary="installer-exited", exitCode=result.returncode, pythonPresent=python.is_file())
        if current_account:
            install_diagnostic(stage, root, phase, report)
            diagnosed = True
        account.need(result.returncode == 0, "The actual Inno installer did not finish")
        report["boundary"] = "installed-python" if report["pythonPresent"] else "missing-python"
        account.need(report["pythonPresent"], "Setup did not leave its native installed Python")
    except BaseException as error:
        report["error"] = diagnostics.exception_facts(error)
        raise
    finally:
        if current_account:
            report["seconds"] = round(time.monotonic() - started, 3)
            if report["privateLogCreated"] and not diagnosed:
                install_diagnostic(stage, root, phase, report)
            (exchange / (phase + "-install-diagnostic.json")).write_text(json.dumps(report), encoding="utf-8")
    if current_account:
        account.need(report["privateLog"]["removed"], "The private installer log cleanup is unconfirmed")
    return {"ok": True, "exitCode": result.returncode, "seconds": round(time.monotonic() - started, 3),
            "root": str(root), "python": str(python), "actualExeSha256": prepared["installerSha256"]}


def bound_host(prepared):
    from amplifier_web import windows_consumer as consumer, windows_consumer_payload as payload
    from amplifier_web.windows_consumer_paths import paths
    root = account.installation_folder()
    _, receipt = payload.installation(root)
    account.need(receipt["version"] == prepared["version"] and receipt["revision"] == prepared["revision"]
                 and receipt["delivery"]["target"] == prepared["target"],
                 "The installed payload differs from the exact expected public selection")
    os.environ.update(consumer.environment(root, receipt))
    return root, paths(root, receipt)


def healthy(host, prepared):
    from amplifier_web.auth import data_identity
    expected = {"app": "amplifier-unified", "version": prepared["version"],
                "revision": prepared["revision"], "dataIdentity": data_identity(host.home)}
    deadline = time.monotonic() + 180
    while True:
        health = host.http("GET", "/api/health")
        account.need(all(health.get(k) == v for k, v in expected.items()), "The authenticated installed host changed")
        updates = host.http("GET", "/api/state").get("updates") or {}
        if updates.get("phase") not in {"checking", "staging", "installing", "awaiting_restart"}:
            return health
        account.need(time.monotonic() < deadline, "Ordinary maintenance has not settled")
        time.sleep(2)


def post(host, prepared, ledger, path, step, action, args):
    identity = "inno-" + ledger["case"] + "-" + step
    exists, receipt = host.command(identity)
    if exists:
        return api.accepted(receipt)
    account.need(step not in ledger["actions"], "An uncertain original action cannot be replayed")
    healthy(host, prepared)
    ledger["actions"][step] = {"id": identity, "action": action}
    path.write_text(json.dumps(ledger), encoding="utf-8")
    return api.accepted(host.http("POST", "/api/actions", {"id": identity, "action": action, "args": args}))


def snapshot(host, paths, session):
    from amplifier_web.auth import data_identity
    from amplifier_web.session_files import sessions_dir
    row = host.session(session)
    account.need(row is not None, "The owned chat is unavailable")
    transcript = sessions_dir(row["workspace"]) / (row.get("runtimeSessionId") or row["id"]) / "transcript.jsonl"
    rows = [json.loads(line) for line in api.read(transcript).splitlines() if line.strip()]
    account.need(len(rows) <= 100, "The owned chat history exceeded its finite test scope")
    secret = host.home / "config/auth/session-secret"
    return {"paths": {key: str(value) for key, value in paths.items()}, "dataIdentity": data_identity(host.home),
        "tls": api.tls_material(host.home), "settings": api.digest(api.read(host.home / "config/server.yaml")),
        "selection": row.get("selection"), "stop": row.get("interruptionRevision", 0),
        "queue": row.get("queuedMessages"), "history": rows,
        "sessionSecret": api.digest(api.read(secret, secret=True)) if secret.exists() else None}


def prepare_trust(root, home, steps):
    """Existing exact certificate-question owner; no native UI or model input."""
    from amplifier_web import windows_installation
    marks, notices, asked = account.certificate_marks(home), [], []
    urls, pin = account.trust_targets(home)
    original_notice = windows_installation.owner_notice
    def notice(message, *, confirm=False):
        account.need(not confirm, "Unexpected extra installation confirmation")
        notices.append({"confirm": confirm, "message": message})
        return True
    try:
        windows_installation.owner_notice = notice
        with account.answering(steps, asked, "install", "yes", marks):
            trusted = windows_installation.review_browser_trust(root, urls, pin)
    finally:
        windows_installation.owner_notice = original_notice
    account.need(trusted and account.one_question(asked, "yes")
                 and account.windows_root_has(marks[1]), "The exact native trust consent did not complete")
    steps.report["trust"] = {"asked": asked, "notices": notices,
                             "scope": "real Windows question; app preamble recorded by fixture"}


def ordinary_shortcut(root):
    from amplifier_web import windows_consumer_shell as shell
    from amplifier_web.windows_files import directory
    row = shell._entry_record(root)
    account.need(row["status"] == "installed", "The Start-menu installation is incomplete")
    folder, name = Path(row["folder"]), "Amplifier Unified.lnk"
    python, entries = shell.entries(root)
    with directory(folder, owned_root=folder, create=False) as owned:
        account.need(api.digest(owned.read_private(name, limit=65536)) == row["links"][name],
                     "The installed Start-menu shortcut bytes changed")
        with shell.shell_link() as link:
            account.need(link.read(folder / name) == (str(python), entries[name]),
                         "The Start-menu shortcut no longer opens this installation")
    return folder / name, row["links"][name]


def ordinary_entry(stage, exchange, prepared, steps):
    """One real native entry/reopen; prepared host, no credential or model."""
    account.need(prepared.get("ordinaryEntryOnly") is True and sysconfig.get_platform() == "win-arm64",
                 "Use the admitted current-account ordinary ARM entry scope")
    account.need("CONSUMER_QUALIFICATION_OPENAI_API_KEY" not in os.environ,
                 "Ordinary entry must not receive a model credential")
    identity = current_identity(stage, prepared)
    from amplifier_web import windows_consumer as consumer
    root, paths = bound_host(prepared)
    selected_desktop = native_selection(root, prepared, evidence=exchange / "ordinary-entry-selection.json")
    native_absent(root)
    try:
        with first_failed_service_status(root, paths, steps):
            asyncio.run(consumer.launch(root, open_browser=False))
    except Exception:
        try:
            steps.report["afterFailedStart"] = later_start_observation(root, paths)
            steps.save()
        except Exception:
            pass  # Preserve the original start error even if its optional record fails.
        raise
    host = api.Host(paths["home"])
    health = healthy(host, prepared)
    prepare_trust(root, host.home, steps)
    steps.report.update(preparedHost={key: health[key] for key in ("app", "version", "revision")},
                        preparedTrust=True)
    steps.save()
    shortcut = ordinary_shortcut(root)
    entry = load("inno_ordinary_entry", Path(stage) / "tests/fixtures/windows_native_entry.py")
    result = entry.run(shortcut[0], root / "bin/desktop/Amplifier.exe", identity["token"]["desktopSession"],
                       exchange / "ordinary-entry-ui.json")
    account.need(result.get("ok") is True, "The original ordinary native entry did not complete; no replay")
    baseline = result.get("baseline")
    account.need(isinstance(baseline, dict) and baseline.get("enumerationComplete") is True
                 and type(baseline.get("processCount")) is int
                 and ((baseline.get("kind") == "absent" and baseline["processCount"] == 0
                       and baseline.get("registration") in {"absent", "verified"}
                       and result.get("backgroundVerified") is False and result.get("background") is None)
                      or (baseline.get("kind") == "background" and baseline["processCount"] == 1
                          and baseline.get("registration") == "verified"
                          and result.get("backgroundVerified") is True)),
                 "The ordinary native entry baseline was not verified; no replay")
    native_absent(root)
    account.need(native_selection(root, prepared) == selected_desktop and ordinary_shortcut(root) == shortcut,
                 "The installed native app or shortcut changed during entry")
    bound_host(prepared)
    baseline_scope = ("verified native-process absence" if baseline["kind"] == "absent"
                      else "verified registered background shell")
    return {"ok": True, "desktop": selected_desktop, "ordinaryEntry": result,
            "nativeProcessesAbsent": True, "modelCredentialUsed": False,
            "scope": f"prepared trusted host; {baseline_scope} to first visible workspace and same-process/window reopen",
            "freshWebViewProfileQualified": False,
            "documentLifetimeMeasured": False, "draftContinuityTested": False, "standardUserQualified": False}


def native_background(stage, exchange, phase, root, prepared, *, current_account=False):
    """Read the expected supervised shell without foreground or input effects."""
    selection = native_selection(root, prepared)
    token = (current_identity(stage, prepared)["token"] if current_account else account.token_facts())
    shortcut = ordinary_shortcut(root)
    entry = load("inno_native_entry", Path(stage) / "tests/fixtures/windows_native_entry.py")
    receipt = exchange / (phase + "-native-background.json")
    result = entry.observe_background(shortcut[0], root / "bin/desktop/Amplifier.exe",
                                      token["desktopSession"], receipt)
    account.need(result.get("ok") is True and result.get("backgroundVerified") is True,
                 "The expected background shell was not verified; no native input")
    return {"helper": entry, "selection": selection, "shortcut": shortcut,
            "session": token["desktopSession"], "receipt": receipt, "result": result}


def native_quit(root, prepared, exchange, phase, observed):
    """Use one normal owned Quit, then retain strict absence before replacement."""
    account.need(native_selection(root, prepared) == observed["selection"]
                 and ordinary_shortcut(root) == observed["shortcut"],
                 "The observed native installation changed before Quit")
    result = observed["helper"].quit_owned(observed["shortcut"][0], root / "bin/desktop/Amplifier.exe",
        observed["session"], exchange / (phase + "-native-quit.json"), observed=observed["receipt"])
    account.need(result.get("ok") is True and result.get("nativeQuitVerified") is True,
                 "The original normal native Quit did not complete; no replay")
    native_absent(root)
    account.need(native_selection(root, prepared) == observed["selection"]
                 and ordinary_shortcut(root) == observed["shortcut"],
                 "The installed native app or shortcut changed during Quit")
    return result


def native_cleanup(stage, root, prepared):
    """Settle only a freshly verified background shell; never replay uncertain UI."""
    exchange = Path(prepared["exchange"])
    actions = [exchange / (name + ".json") for name in
               ("ordinary-entry-ui", "seed-native-quit", "retained-native-quit", "cleanup-native-quit")]
    entry = None
    if any(os.path.lexists(path) for path in actions):
        entry = load("inno_native_cleanup", Path(stage) / "tests/fixtures/windows_native_entry.py")
        account.need(entry.cleanup_input_safe(actions), "Prior native input is unconfirmed; cleanup will not replay it")
    try:
        native_absent(root)
        return
    except NativeProcessesPresent:
        pass  # Aggregate text is not a process identity or input authority.
    if entry is None:
        entry = load("inno_native_cleanup", Path(stage) / "tests/fixtures/windows_native_entry.py")
        account.need(entry.cleanup_input_safe(actions), "Prior native input is unconfirmed; cleanup will not replay it")
    observed = native_background(stage, exchange, "cleanup", root, prepared, current_account=True)
    account.need(entry.cleanup_input_safe(actions, current=observed["result"]["native"]),
                 "The current native identity contradicts its prior Quit; cleanup held")
    native_quit(root, prepared, exchange, "cleanup", observed)


def model(stage, exchange, phase, prepared, steps, *, current_account=False):
    python_platform = sysconfig.get_platform()
    account.need(python_platform == {"windows-x86_64": "win-amd64", "windows-aarch64": "win-arm64"}[prepared["target"]],
                 "The installed test interpreter must be native to the selected Windows target")
    from amplifier_web import windows_consumer as consumer
    root, paths = bound_host(prepared)
    with first_failed_service_status(root, paths, steps):
        asyncio.run(consumer.launch(root, open_browser=False))
    host = api.Host(paths["home"])
    healthy(host, prepared)
    if phase == "seed":
        prepare_trust(root, host.home, steps)
    combined = bool(INSTALLERS[prepared["target"]].get("desktop"))
    if combined:
        observed = native_background(stage, exchange, phase, root, prepared, current_account=current_account)
    else:
        opened = asyncio.run(consumer.launch(root, open_browser=True))
        account.need(opened.get("browser", {}).get("opened") is True, "The ordinary browser entry was not acknowledged")
    path = exchange / "model-ledger.json"
    if phase == "seed":
        ledger = {"case": uuid.uuid4().hex, "session": str(uuid.uuid4()), "actions": {}}
        ledger["provider"] = "inno-" + ledger["case"]
        if current_account:
            current_identity(stage, prepared)
            with current_private(stage) as private:
                raw = private.read_private("connection.json", limit=64 * 1024)
        else:
            raw, owner, changeable = account.read_protected(stage / "connection.json")
            account.need(owner == account.ADMINISTRATORS and not changeable, "The model connection is not protected")
        connection = json.loads(raw)
        account.need(set(connection) == {"apiKey", "baseUrl", "model"}
                     and connection["baseUrl"] == api.ENDPOINT and connection["model"] == api.MODEL,
                     "Use the configured exact test connection")
        post(host, prepared, ledger, path, "provider", "providers.save", {"id": ledger["provider"],
            "module": "provider-openai", "scope": "global", "apiKey": connection["apiKey"],
            "config": {"default_model": api.MODEL, "base_url": api.ENDPOINT}})
        del connection, raw
        receipt = post(host, prepared, ledger, path, "create", "session.create", {"id": ledger["session"],
            "title": "Inno installer verification", "bundle": "work", "select": False,
            "location": {"kind": "managed"}, "selection": {"instance": ledger["provider"], "model": api.MODEL}})
        ledger["session"] = receipt.get("sessionId") or (receipt.get("result") or {}).get("sessionId")
        account.need(isinstance(ledger["session"], str), "No original chat creation identity")
        post(host, prepared, ledger, path, "naming", "session.naming", {"id": ledger["session"], "automatic": False})
    else:
        ledger = json.loads(path.read_text(encoding="utf-8"))
        account.need(snapshot(host, paths, ledger["session"]) == ledger["baseline"],
                     "Repair changed the saved chat, identity, settings, Stop or held input")
    nonce = "INNO-" + phase.upper() + "-" + ledger["case"].upper()
    row = host.session(ledger["session"])
    post(host, prepared, ledger, path, phase, "conversation.send", {"sessionId": ledger["session"],
        "text": "Reply with exactly " + nonce + ". Do not use tools or change files.",
        "expectedInterruptionRevision": row.get("interruptionRevision", 0), "preserveDraft": True})
    identity = ledger["actions"][phase]["id"]
    deadline = time.monotonic() + 300
    while True:
        row = host.session(ledger["session"])
        generation = row.get("collaborationGeneration") or {}
        if generation.get("terminal") and identity in generation.get("inputIds", []):
            proof = api.turn_proof(row, identity, nonce)
            break
        account.need(time.monotonic() < deadline, "The original model input did not settle; it was not replayed")
        time.sleep(1)
    if phase == "seed":
        post(host, prepared, ledger, path, "stop", "conversation.stop", {"sessionId": ledger["session"]})
        row = host.session(ledger["session"])
        post(host, prepared, ledger, path, "held", "conversation.send", {"sessionId": ledger["session"],
            "deliveryMode": "after_turn", "text": "Keep this test input held throughout repair.",
            "expectedInterruptionRevision": row.get("interruptionRevision", 0)})
        ledger["baseline"] = snapshot(host, paths, ledger["session"])
        account.need(ledger["baseline"]["stop"] > 0
                     and ledger["baseline"]["queue"].get("status") == "held", "The test input was not held")
        path.write_text(json.dumps(ledger), encoding="utf-8")
    else:
        post(host, prepared, ledger, path, "archive", "session.archive", {"id": ledger["session"]})
        post(host, prepared, ledger, path, "provider-remove", "providers.remove", {"id": ledger["provider"], "scope": "global"})
        account.need(host.archived(ledger["session"]), "The owned chat was not archived")
    result = {"ok": True, "pythonPlatform": python_platform, "browserOpenAcknowledged": not combined,
              "normalNativeEntryTested": False, "chat": proof,
              "continuity": "preserved" if phase == "retained" else "baseline saved"}
    if combined:
        # Quit stops the local service too. Save the seed's protected baseline
        # first; the retained phase checks it after ordinary repair/start and
        # completes its real AFTER reply/archive before this final Quit.
        result.update(nativeBackground=observed["result"],
                      nativeQuit=native_quit(root, prepared, exchange, phase, observed),
                      nativeProcessesAbsent=True)
    return result


def standard(stage, exchange, phase):
    stage, exchange = Path(stage), Path(exchange)
    admit(stage, exchange, phase)
    return phase_result(stage, exchange, phase)


def current(stage, exchange, phase):
    stage, exchange = Path(stage), Path(exchange)
    prepared = selected(json.loads((stage / "prepared.json").read_text(encoding="utf-8")))
    account.need((stage, exchange) == account.folders(), "Use only this run's prepared folders")
    current_identity(stage, prepared)
    with (exchange / (phase + ".started")).open("x") as marker:
        marker.write(str(os.getpid()))
    return phase_result(stage, exchange, phase, current_account=True)


def principal_kind(sid, user):
    return ("token-user" if sid == user else
            {"S-1-5-32-544": "administrators", "S-1-5-18": "system",
             "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464": "trusted-installer"}.get(sid, "other"))


def launcher_custody(stage, prepared):
    """Closed read-only facts at a refusal, never authority for a later effect."""
    report = {"scope": "installed launcher and current token metadata only; not install/cleanup authority"}
    try:
        current_identity(stage, prepared)
        from amplifier_web import windows_files as files
        api, c = files._API(), files.C
        token = files.HANDLE()
        api.ok(api.OpenProcessToken(api.GetCurrentProcess(), 8, c.byref(token)))
        try:
            size = files.DWORD()
            api.GetTokenInformation(token, 4, None, 0, c.byref(size))  # TokenOwner, not TokenUser.
            account.need(0 < size.value <= 4096, "Invalid token-owner metadata size")
            buffer = c.create_string_buffer(size.value)
            api.ok(api.GetTokenInformation(token, 4, buffer, size, c.byref(size)))
            report["tokenDefaultOwner"] = principal_kind(api.sid_text(c.cast(buffer, c.POINTER(files.PVOID))[0]), api.sid)
        finally:
            api.close(token)
        handle = api.open(account.installation_folder() / "bin/amplifier-unified.exe")
        try:
            owner, dacl, descriptor = files.PVOID(), files.PVOID(), files.PVOID()
            status = api.GetSecurityInfo(handle, 1, 5, c.byref(owner), None,
                                         c.byref(dacl), None, c.byref(descriptor))
            if status:
                raise c.WinError(status)
            try:
                control, revision = files.WORD(), files.DWORD()
                api.ok(api.GetSecurityDescriptorControl(descriptor, c.byref(control), c.byref(revision)))
                report.update(launcherOwner=principal_kind(api.sid_text(owner), api.sid),
                              daclPresent=bool(control.value & 4), daclNonNull=bool(dacl),
                              daclProtected=bool(control.value & 0x1000))
            finally:
                api.LocalFree(descriptor)
        finally:
            api.close(handle)
    except BaseException as error:
        report.update(failure(error))
    return report


def phase_result(stage, exchange, phase, *, current_account=False):
    steps = account.Steps(exchange / (phase + ".json"), (phase,))
    prepared = None
    try:
        steps.begin(phase)
        account.need(phase != "cleanup" or current_account, "The standard account retains its original cleanup owner")
        prepared = selected(json.loads((stage / "prepared.json").read_text(encoding="utf-8")))
        result = (current_uninstall(stage, prepared, steps) if phase == "cleanup" else
                  install(stage, exchange, phase, prepared, current_account=current_account) if phase in {"fresh", "repair"}
                  else native_checks(bound_host(prepared)[0], prepared, exchange) if phase == "native"
                  else ordinary_entry(stage, exchange, prepared, steps) if phase == "ordinary-entry" and current_account
                  else model(stage, exchange, phase, prepared, steps, current_account=current_account))
        steps.report.update(result)
        steps.passed(phase)
    except BaseException as error:
        steps.report.update(ok=False, **failure(error))
        if current_account and prepared is not None and phase in {"seed", "cleanup"} and isinstance(error, PermissionError):
            steps.report["launcherCustody"] = launcher_custody(stage, prepared)
    return steps.finish()


def current_uninstall(stage, prepared, steps):
    """Only the admitted fresh installation; keep the runner account and profile."""
    from amplifier_web.windows_consumer_paths import defaults
    current_identity(stage, prepared)
    temporary = {name: os.environ.get(name) for name in ("TEMP", "TMP")}
    try:
        root, paths = bound_host(prepared)
    finally:
        # Binding selects the installed environment before delete_everything
        # captures it. Keep later fixture observers outside the removed root.
        for name, value in temporary.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
    account.need(paths == defaults(root), "Never delete adopted or foreign data")
    if INSTALLERS[prepared["target"]].get("desktop"):
        native_cleanup(stage, root, prepared)
    again = account.load("inno_cleanup_owner", stage / "tests/fixtures/windows_start_again_native.py")
    never_started = not any((Path(prepared["exchange"]) / (phase + ".started")).exists()
                            for phase in ("seed", "retained", "ordinary-entry"))
    marks, notices, asked = certificate_for_cleanup(paths["home"], never_started=never_started), [], []
    was_trusted = marks is not None and account.windows_root_has(marks[1])
    # Existing exact run/account/selection custody owns this private directory.
    # Keep the report outside the installation; never replace an earlier attempt.
    with current_private(stage) as private:
        private.publish_private("after-exit.json", b"", replace=False)
    with (account.answering(steps, asked, "delete", "yes", marks) if marks is not None else nullcontext()):
        removed = account.delete_everything(again, root, notices, report=current_folder() / "after-exit.json")
    account.need(account.delete_questions(notices, root), "The exact two delete choices were not recorded")
    account.need(removed.get("ok") is True and removed.get("userDataRetained") is False
                 and removed.get("kept") == [] and removed.get("afterExit") is True
                 and not removed.get("programLeft"), "The normal uninstall did not finish")
    account.need(removed.get("certificate") == "none" if marks is None else not account.windows_root_has(marks[1]),
                 "The owned certificate outcome was not confirmed")
    account.need(not was_trusted or account.one_question(asked, "yes"), "The exact owned trust deletion was not confirmed")
    return {"ok": True, "uninstall": removed, "certificateAbsent": True,
            "certificateState": "not-created" if marks is None else "absent-after-uninstall",
            "runnerAccountRetained": True, "runnerSessionRetained": True}


def certificate_for_cleanup(home, *, never_started=False):
    """Do not invent TLS merely to clean up an installation that never started."""
    from amplifier_web.windows_files import directory
    tls = home / "config/tls"
    with directory(home, owned_root=home, create=False):
        try:
            with directory(tls, owned_root=home, create=False):
                return account.certificate_marks(home)
        except FileNotFoundError:
            # An existing directory with partial material remains a refusal.
            # Only the admitted fresh /NOSTART case can have no TLS yet.
            if not never_started or os.path.lexists(tls):
                raise
            return None


def remove_current_state(stage, prepared):
    """Delete only our exact private files and their empty directory handle."""
    current_identity(stage, prepared)
    files = load("inno_private_cleanup", Path(stage) / "amplifier_web/windows_files.py")
    root = current_folder()
    with current_private(stage) as private:
        expected = private._pins[-1][2]
        for name in ("probe.json", "identity.json"):
            try:
                raw = private.read_private(name, limit=64 * 1024)
            except FileNotFoundError:
                continue
            if name == "probe.json":
                account.need(raw == b'current-account-private-admission\n', "The private probe changed")
            private.remove_private(name, hashlib.sha256(raw).hexdigest())
    api = files._API()
    handle = api.open(root, directory=True, cleanup=True, exclusive=True)
    try:
        api.validate_acl(handle, private=True)
        account.need(files._identity(api.info(handle, root, directory=True)) == expected,
                     "The owned temporary folder changed; removal refused")
        # FileDispositionInfo removes this exact empty object; no tree walk.
        delete = files.BYTE(1)
        api.ok(api.SetFileInformationByHandle(handle, 4, files.C.byref(delete), files.C.sizeof(delete)))
    finally:
        api.close(handle)


def current_after_exit_report(stage, *, root):
    """One private read at the existing verifier; no new wait or process-settlement claim."""
    result = {"scope": "after-exit helper report; process settlement unconfirmed",
              "status": "unconfirmed", "code": "private-read-refused", "fileCleanup": "retained-unconfirmed"}
    try:
        with current_private(stage) as private:
            raw = private.read_private("after-exit.json", limit=16384)
            result.pop("code")
            result.update(account.after_exit_projection(raw, root=root))
            if result["status"] == "observed":
                try:
                    # Existing removal pins the deletion object, verifies its private
                    # ACL/bytes and removes through that identity-bound handle.
                    # An open writer or changed content refuses; never fall back to paths.
                    private.remove_private("after-exit.json", hashlib.sha256(raw).hexdigest())
                    result["fileCleanup"] = "removed"
                except Exception:
                    result["fileCleanup"] = "refused-retained"
    except FileNotFoundError:
        result = {"scope": result["scope"], "status": "unconfirmed", "code": "report-not-observed",
                  "fileCleanup": result["fileCleanup"]}
    except Exception:
        result = {"scope": result["scope"], "status": "unconfirmed", "code": "private-read-refused",
                  "fileCleanup": result["fileCleanup"]}
    return result


def cleanup_current():
    """Request uninstall, then exit so its after-exit helper can finish."""
    stage, exchange = account.folders()
    # A failed action keeps its original receipt; verification never retries it.
    if account.saved("inno-cleanup-action.json") is not None:
        return False
    report = {"ok": False, "scope": "uninstall action only; final cleanup requires a separate verifier"}
    try:
        if not os.path.lexists(current_folder() / "identity.json"):
            absent = not os.path.lexists(current_folder())
            report.update(ok=absent, admitted=False)
        else:
            prepared = selected(account.saved("prepared.json"))
            identity = current_identity(stage, prepared)
            report.update(admitted=True, identity=identity)
            remove_current_secret(stage)
            root = Path(identity["root"])
            report["uninstallRequired"] = os.path.lexists(root)
            if report["uninstallRequired"]:
                account.need((exchange / "fresh.started").is_file(), "No owned installation phase started")
                report["uninstall"] = current_child(prepared, root / "host/python/python.exe", "cleanup", timeout=6 * 60)
            report["ok"] = True
    except BaseException as error:
        report.update(failure(error))
    report["privateCredentialRemoved"] = not os.path.lexists(current_folder() / "connection.json")
    report["ok"] = report["ok"] and report["privateCredentialRemoved"]
    account.save("inno-cleanup-action.json", report)
    return report["ok"]


def verify_current_cleanup():
    """Run in a later runner-Python process, never the uninstall child's parent."""
    stage, exchange = account.folders()
    report = {"ok": False, "scope": "owned installation only; current account/profile/session retained",
              "privateDirectoryRemoved": False}
    try:
        action = account.saved("inno-cleanup-action.json")
        report["actionOk"] = isinstance(action, dict) and action.get("ok") is True
        account.need(report["actionOk"] and action.get("privateCredentialRemoved") is True,
                     "The original cleanup action did not complete; no replay")
        if action.get("admitted") is False:
            account.need(not os.path.lexists(current_folder()), "Unadmitted private state remains")
            report.update(ok=True, admitted=False, privateDirectoryRemoved=True)
        else:
            account.need(action.get("admitted") is True, "The cleanup action has no admitted identity")
            prepared = selected(account.saved("prepared.json"))
            identity = current_identity(stage, prepared)
            account.need(identity == action.get("identity"), "The cleanup action's admitted identity changed")
            uninstall = action.get("uninstall")
            if action.get("uninstallRequired") is True:
                account.need((exchange / "fresh.started").is_file()
                             and isinstance(uninstall, dict) and uninstall == account.saved("inno-cleanup-child.json")
                             and uninstall.get("ok") is True and uninstall.get("finished") is True
                             and uninstall.get("uninstall", {}).get("afterExit") is True,
                             "The original uninstall child is incomplete or changed")
                report["uninstall"] = uninstall
            else:
                account.need(action.get("uninstallRequired") is False and uninstall is None
                             and account.saved("inno-cleanup-child.json") is None,
                             "The cleanup action's uninstall result changed")
            root = Path(identity["root"])
            deadline = time.monotonic() + 240
            while os.path.lexists(root) and time.monotonic() < deadline:
                time.sleep(3)
            if action["uninstallRequired"]:
                current_identity(stage, prepared)
                report["afterExit"] = current_after_exit_report(stage, root=root)
            account.need(not os.path.lexists(root), "The owned installation remains; no raw deletion is allowed")
            account.need(not any(account.task("state", name)["exists"] for name in current_tasks(identity["token"]["sid"])),
                         "An owned application task remains")
            current_identity(stage, prepared)
            account.need(not action["uninstallRequired"] or report["afterExit"]["fileCleanup"] == "removed",
                         "The after-exit report remains unconfirmed; retain its private state")
            remove_current_state(stage, prepared)
            account.need(not os.path.lexists(current_folder()), "The owned temporary folder remains")
            report.update(ok=True, installationAbsent=True, applicationTasksAbsent=True,
                          runnerAccountRetained=True, runnerSessionRetained=True, privateDirectoryRemoved=True)
    except BaseException as error:
        report.update(failure(error))
    report["privateCredentialRemoved"] = not os.path.lexists(current_folder() / "connection.json")
    report["ok"] = report["ok"] and report["privateCredentialRemoved"]
    account.save("inno-cleanup.json", report)
    return report["ok"]


def cleanup():
    stage, exchange = account.folders()
    (stage / "connection.json").unlink(missing_ok=True)
    for phase in ("fresh", "native", "native-checks", "native-selection", "seed", "repair", "retained",
                  "seed-native-background", "seed-native-quit", "retained-native-background", "retained-native-quit"):
        value = account.read_json(exchange / (phase + ".json"))
        if value is not None:
            account.save("inno-" + phase + ".json", value)
    owned = account.saved("ownership.json")
    launcher_gone = True
    if owned and owned.get("sid") and account.whose(owned["user"], owned["mark"]) == "this run's":
        launcher_gone = not account.task("remove", "AmplifierUnifiedLauncher-" + owned["sid"])["exists"]
    done = account.cleanup()
    account.save("inno-cleanup.json", {"ok": done and launcher_gone,
        "launcherTaskRemoved": launcher_gone, "privateCredentialRemoved": not (stage / "connection.json").exists()})
    return done and launcher_gone


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("prepare", "run", "cleanup", "verify-cleanup", "standard", "current", "retained-native"))
    parser.add_argument("--validator-root", type=Path)
    parser.add_argument("--receipt", type=Path)
    parser.add_argument("--native-selection", choices=("production", "focus-diagnostic"))
    parser.add_argument("--target", choices=("windows-x86_64", "windows-aarch64"))
    parser.add_argument("--version")
    parser.add_argument("--revision")
    parser.add_argument("--channel", choices=("experimental", "preview", "recommended"))
    parser.add_argument("--original")
    parser.add_argument("--stage")
    parser.add_argument("--exchange")
    parser.add_argument("--phase", choices=("fresh", "native", "ordinary-entry", "seed", "repair", "retained", "cleanup"))
    parser.add_argument("--ordinary-entry-only", action="store_true")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--account-only", action="store_true")
    mode.add_argument("--current-account", action="store_true")
    args = parser.parse_args()
    if args.operation == "retained-native":
        if (not args.validator_root or not args.receipt or args.account_only or args.current_account or args.ordinary_entry_only
                or any(value is not None for value in (args.target, args.version, args.revision, args.channel,
                                                       args.original, args.stage, args.exchange, args.phase))):
            parser.error("The retained-native check requires its exact reader source and a new receipt")
        raise SystemExit(0 if run_retained_native(args.validator_root, args.receipt,
            native_selection=args.native_selection or "production")["ok"] else 1)
    if args.native_selection is not None:
        parser.error("--native-selection applies only to retained-native")
    if args.ordinary_entry_only and (not args.current_account or args.operation not in {"prepare", "run"}):
        parser.error("--ordinary-entry-only requires --current-account and prepare/run")
    if args.phase == "ordinary-entry" and args.operation != "current":
        parser.error("The ordinary-entry phase requires the admitted current account")
    if args.account_only and args.operation != "run":
        parser.error("--account-only applies only to run")
    if args.current_account and args.operation not in {"prepare", "run", "cleanup", "verify-cleanup"}:
        parser.error("--current-account applies only to prepare/run/cleanup/verify-cleanup")
    if args.operation == "verify-cleanup" and (not args.current_account or any(value is not None for value in
            (args.validator_root, args.receipt, args.target, args.version, args.revision, args.channel,
             args.original, args.stage, args.exchange, args.phase))):
        parser.error("Cleanup verification uses only this run's saved current-account action")
    if args.operation == "standard" and args.phase == "cleanup":
        parser.error("The standard account keeps its existing cleanup owner")
    if args.operation == "standard":
        raise SystemExit(0 if standard(args.stage, args.exchange, args.phase) else 1)
    account.require_disposable_runner()
    result = (current(args.stage, args.exchange, args.phase) if args.operation == "current" else
              run_current(ordinary_entry_only=args.ordinary_entry_only) if args.operation == "run" and args.current_account else
              cleanup_current() if args.operation == "cleanup" and args.current_account else
              verify_current_cleanup() if args.operation == "verify-cleanup" else
              prepare(args) if args.operation == "prepare" else run(account_only=args.account_only)
              if args.operation == "run" else globals()[args.operation]())
    raise SystemExit(0 if result else 1)
