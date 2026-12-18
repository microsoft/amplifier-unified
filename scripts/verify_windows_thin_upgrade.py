#!/usr/bin/env python3
"""Verify live Windows prior-fat -> thin installer upgrade under a disposable standard user.

Reuses tests/fixtures/windows_standard_account_native.py for disposable non-admin
account creation, loopback RDP desktop sign-in, in-session task execution, and
cleanup so Inno maintenance upgrades run under a real standard Windows account
(never elevated Built-in Administrator). Never run on a kept machine.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import traceback

ROOT = Path(__file__).resolve().parents[1]
SELF = "scripts/verify_windows_thin_upgrade.py"
CANARY_TEXT = "canary-windows-chat-preserved"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _tail(path: Path, lines: int = 40) -> str:
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _write_report(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_host(prior_installer: Path, thin_installer: Path, channel: str) -> int:
    account = _load(
        "windows_standard_account_native",
        ROOT / "tests/fixtures/windows_standard_account_native.py",
    )
    account.require_disposable_runner()
    prior_src = prior_installer.resolve()
    thin_src = thin_installer.resolve()
    account.need(prior_src.is_file(), f"Missing prior installer: {prior_src}")
    account.need(thin_src.is_file(), f"Missing thin installer: {thin_src}")

    stage, exchange = account.folders()
    for folder in (stage, exchange):
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True, exist_ok=True)

    for rel in (*account.FILES, SELF):
        dest = stage / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dest)

    installers_dir = stage / "installers"
    installers_dir.mkdir(parents=True, exist_ok=True)
    prior_staged = installers_dir / "prior-fat.exe"
    thin_staged = installers_dir / "thin.exe"
    shutil.copy2(prior_src, prior_staged)
    shutil.copy2(thin_src, thin_staged)

    spec_data = {
        "schemaVersion": 1,
        "prior": str(prior_staged),
        "priorSha256": _sha256(prior_staged),
        "thin": str(thin_staged),
        "thinSha256": _sha256(thin_staged),
        "channel": channel,
    }
    (stage / "upgrade-spec.json").write_text(json.dumps(spec_data, indent=2) + "\n", encoding="utf-8")

    prepared = {
        "stage": str(stage),
        "exchange": str(exchange),
        "python": str(Path(sys.executable).resolve()),
    }
    account.save("prepared.json", prepared)

    report: dict = {"schemaVersion": 1, "ok": False, "channel": channel}
    viewer = None
    try:
        name, password, sid, viewer, session = account.create_signed_in_account(prepared, report)
        del password
        report["desktopSession"] = session
        result = account.in_session(
            sid,
            prepared["python"],
            "upgrade",
            stage,
            exchange,
            timeout=38 * 60,
            fixture=SELF,
        )
        report["upgrade"] = result
        report["ok"] = bool(result.get("ok") is True)
    except BaseException as error:
        report["error"] = f"{type(error).__name__}: {error}"
        report["traceback"] = traceback.format_exc()[-4000:]
    finally:
        account.save("thin-upgrade-result.json", report)
        owned = account.saved("ownership.json")
        if owned:
            try:
                account.sign_out(owned["user"], viewer)
            except BaseException:
                pass
        try:
            account.cleanup()
        except BaseException:
            pass

    print(json.dumps(report, indent=2))
    return 0 if report.get("ok") is True else 1


def _run_installer(exe: Path, log_path: Path, extra_args: list[str] | None = None) -> dict:
    t0 = time.monotonic()
    cmd = [
        str(exe),
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/NOOPEN",
        "/NOSTART",
        *(extra_args or []),
        f"/LOG={log_path}",
    ]
    proc = subprocess.run(cmd, timeout=15 * 60, capture_output=True)
    return {
        "exitCode": proc.returncode,
        "seconds": round(time.monotonic() - t0, 2),
        "logTail": _tail(log_path, 40),
    }


def _task_state_snapshot(root: Path) -> dict:
    host_python = root / "host" / "python" / "python.exe"
    if not host_python.is_file():
        return {"available": False}
    proc = subprocess.run(
        [
            str(host_python),
            "-I",
            "-B",
            "-c",
            (
                "import json, sys; from pathlib import Path; "
                "from amplifier_web import windows_service as s; "
                "print(json.dumps(s.task_state(Path(sys.argv[1]))))"
            ),
            str(root / "app"),
        ],
        timeout=30,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return {"available": False, "returncode": proc.returncode, "stderr": proc.stderr[-500:]}
    try:
        return json.loads(proc.stdout.strip().splitlines()[-1])
    except Exception:
        return {"available": False, "stdout": proc.stdout[-500:]}


def _disable_prior_auto_updates(root: Path) -> dict:
    """Seed updates.autoCheck=False via the prior host's Service before first launch.

    Prevents the running prior host from starting a competing background self-update
    while thin Setup is downloading the target release, so CI tests a real steady-state
    running-app upgrade instead of racing an in-flight self-update handoff.
    """
    host_python = root / "host" / "python" / "python.exe"
    if not host_python.is_file():
        return {"ok": False, "error": f"Missing {host_python}"}
    proc = subprocess.run(
        [
            str(host_python),
            "-I",
            "-B",
            "-c",
            (
                "import json, sys; from pathlib import Path; "
                "from amplifier_web.service import AppService; "
                "svc = AppService(Path(sys.argv[1])); "
                "svc.state['settings'].setdefault('updates', {}).update({'autoCheck': False, 'autoInstall': False}); "
                "svc._save(); "
                "svc.db.close(); "
                "print(json.dumps(svc.state['settings']['updates']))"
            ),
            str(root / "app"),
        ],
        timeout=120,
        capture_output=True,
        text=True,
    )
    out: dict = {"ok": proc.returncode == 0, "returncode": proc.returncode}
    if proc.stdout.strip():
        out["stdoutTail"] = proc.stdout.strip()[-500:]
    if proc.stderr.strip():
        out["stderrTail"] = proc.stderr.strip()[-500:]
    return out


def _launch_installed_host(root: Path) -> dict:
    """Run the installed host's first ordinary launch so its scheduled task is registered and listening."""
    host_python = root / "host" / "python" / "python.exe"
    if not host_python.is_file():
        return {"ok": False, "error": f"Missing {host_python}"}
    t0 = time.monotonic()
    proc = subprocess.run(
        [
            str(host_python),
            "-I",
            "-B",
            "-c",
            (
                "import asyncio, json, sys; from pathlib import Path; "
                "from amplifier_web import windows_consumer as c; "
                "res = asyncio.run(c.launch(Path(sys.argv[1]), open_browser=False)); "
                "print(json.dumps(res, default=str))"
            ),
            str(root),
        ],
        timeout=5 * 60,
        capture_output=True,
        text=True,
    )
    out: dict = {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "seconds": round(time.monotonic() - t0, 2),
    }
    if proc.stdout.strip():
        out["stdoutTail"] = proc.stdout.strip()[-1000:]
    if proc.stderr.strip():
        out["stderrTail"] = proc.stderr.strip()[-1000:]
    return out


def _stop_installed_host(root: Path) -> dict:
    """Stop the installed host cleanly via its owned service command so background updates cannot race setup."""
    host_python = root / "host" / "python" / "python.exe"
    t0 = time.monotonic()
    proc = subprocess.run(
        [
            str(host_python),
            "-I",
            "-B",
            "-c",
            (
                "import sys; from pathlib import Path; "
                "from amplifier_web import windows_service as s; "
                "s.command('stop', Path(sys.argv[1]), timeout=180)"
            ),
            str(root / "app"),
        ],
        timeout=4 * 60,
        capture_output=True,
        text=True,
    )
    out: dict = {
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "seconds": round(time.monotonic() - t0, 2),
    }
    if proc.stderr.strip():
        out["stderrTail"] = proc.stderr.strip()[-1000:]
    return out


def _collect_temp_failures(root: Path) -> dict[str, str]:
    temp_dir = root / "temp"
    if not temp_dir.is_dir():
        return {}
    return {
        item.name: item.read_text(encoding="utf-8", errors="replace")[:2000]
        for item in sorted(temp_dir.glob("*-failure.json"))
    }


def _collect_failure_diagnostics(root: Path, install_receipt: Path, setup_log: Path) -> dict:
    updates_dir = root / "app" / "updates"
    setup_markers = (
        [
            line
            for line in setup_log.read_text(encoding="utf-8", errors="replace").splitlines()
            if any(tok in line for tok in ("AmplifierSetup", "Refused", "Exception", "maintenance", "stop", "Stop"))
        ][-40:]
        if setup_log.is_file()
        else []
    )
    updates_json = {}
    if updates_dir.is_dir():
        for p in sorted(updates_dir.iterdir()):
            if p.is_file() and p.suffix == ".json":
                updates_json[p.name] = p.read_text(encoding="utf-8", errors="replace")[:1000]
    return {
        "taskStateAfterFailure": _task_state_snapshot(root),
        "installReceiptAfterFailure": (
            json.loads(install_receipt.read_text(encoding="utf-8"))
            if install_receipt.is_file()
            else None
        ),
        "updatesDirEntries": (
            sorted(p.name for p in updates_dir.iterdir())
            if updates_dir.is_dir()
            else []
        ),
        "updatesJson": updates_json,
        "setupLogMarkers": setup_markers,
    }


def _execute_upgrade(account, stage: Path, exchange: Path, report: dict, report_path: Path) -> None:
    def checkpoint() -> None:
        _write_report(report_path, report)

    spec = json.loads((stage / "upgrade-spec.json").read_text(encoding="utf-8"))
    prior, thin, channel = Path(spec["prior"]), Path(spec["thin"]), spec["channel"]
    account.need(_sha256(prior) == spec["priorSha256"], "Staged prior installer hash changed")
    account.need(_sha256(thin) == spec["thinSha256"], "Staged thin installer hash changed")

    prior_res = _run_installer(prior, exchange / "prior-setup.log")
    report["priorInstall"] = prior_res
    checkpoint()
    account.need(prior_res["exitCode"] == 0, f"Prior fat installer failed with exit code {prior_res['exitCode']}")

    root = account.installation_folder()
    install_receipt = root / "consumer-install.json"
    account.need(install_receipt.is_file(), f"Missing {install_receipt} after prior install")
    disable_res = _disable_prior_auto_updates(root)
    report["priorDisableAutoUpdates"] = disable_res
    checkpoint()
    account.need(disable_res["ok"], f"Disabling prior host auto-updates failed: {disable_res}")
    launch_res = _launch_installed_host(root)
    report["priorLaunch"] = launch_res
    checkpoint()
    account.need(launch_res["ok"], f"Prior host first launch failed: {launch_res}")

    before_task = _task_state_snapshot(root)
    before = json.loads(install_receipt.read_text(encoding="utf-8"))
    report["beforeInstall"] = {
        "version": before.get("version"),
        "deliveryKind": (before.get("delivery") or {}).get("kind"),
        "taskState": before_task,
    }
    checkpoint()
    account.need(
        before_task.get("state") == "running",
        f"Expected prior host scheduled task to remain running before thin upgrade, got {before_task}",
    )
    canary = root / "canary-chat.txt"
    canary.write_text(CANARY_TEXT + "\n", encoding="utf-8")

    # Upgrade directly over the live running prior host (no manual pre-stop) so CI
    # exercises the real consumer path including _wait_for_stopped and launcher settle.
    upgrade_res = _run_installer(thin, exchange / "thin-upgrade-setup.log", [f"/CHANNEL={channel}"])
    report["thinUpgrade"] = upgrade_res
    failures = _collect_temp_failures(root)
    if failures:
        report["tempFailures"] = failures
    if upgrade_res["exitCode"] != 0:
        report["failureDiagnostics"] = _collect_failure_diagnostics(
            root, install_receipt, exchange / "thin-upgrade-setup.log"
        )
    checkpoint()
    account.need(
        upgrade_res["exitCode"] == 0,
        f"Thin upgrade over running prior fat install failed with exit code {upgrade_res['exitCode']}",
    )

    after = json.loads(install_receipt.read_text(encoding="utf-8"))
    report["afterInstall"] = {
        "version": after.get("version"),
        "deliveryKind": (after.get("delivery") or {}).get("kind"),
        "hasConsumerShell": (root / "consumer-shell.json").is_file(),
        "hasComplete": (root / "unified-setup-complete.json").is_file(),
        "taskState": _task_state_snapshot(root),
    }
    checkpoint()
    account.need(
        after.get("version") != before.get("version"),
        f"Version did not advance from {before.get('version')}",
    )
    account.need(
        (after.get("delivery") or {}).get("kind") == "composed",
        f"Expected composed delivery after thin upgrade, got {after.get('delivery')}",
    )
    account.need(canary.is_file(), "Canary user data file disappeared during upgrade")
    actual_canary = canary.read_text(encoding="utf-8").strip()
    account.need(actual_canary == CANARY_TEXT, f"Canary file altered: {actual_canary!r}")
    report["canaryPreserved"] = True

    post_launch = _launch_installed_host(root)
    report["postUpgradeLaunch"] = post_launch
    checkpoint()
    account.need(post_launch["ok"], f"Upgraded host launch failed: {post_launch}")
    post_task = _task_state_snapshot(root)
    report["postUpgradeTaskState"] = post_task
    checkpoint()
    account.need(
        post_task.get("state") == "running",
        f"Expected upgraded host scheduled task to be running after launch, got {post_task}",
    )
    report["postUpgradeStop"] = _stop_installed_host(root)
    checkpoint()


def run_standard(stage: Path, exchange: Path, phase: str) -> int:
    account = _load(
        "windows_standard_account_native",
        stage / "tests/fixtures/windows_standard_account_native.py",
    )
    report_path = exchange / f"{phase}.json"
    report: dict = {"schemaVersion": 1, "phase": phase, "finished": False, "ok": False}
    _write_report(report_path, report)
    try:
        raw, owner, changeable = account.read_protected(stage / "account.json")
        identity = json.loads(raw)
        token = account.token_facts()
        account.admit_standard(
            identity,
            token,
            owner,
            changeable or account.read_protected(stage, folder=True)[2],
        )
        account.need(account.standard_token(token, identity), "Must run as the disposable standard user")
        report["token"] = {
            "sid": token["sid"],
            "memberOfAdministrators": token["memberOfAdministrators"],
            "elevated": token.get("elevated"),
        }
        _execute_upgrade(account, stage, exchange, report, report_path)
        report["ok"] = True
    except BaseException as error:
        report["error"] = f"{type(error).__name__}: {error}"
        report["traceback"] = traceback.format_exc()[-4000:]
    finally:
        report["finished"] = True
        _write_report(report_path, report)
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_run = sub.add_parser("run", help="Create disposable standard user and run live upgrade test")
    p_run.add_argument("--prior-installer", type=Path, required=True)
    p_run.add_argument("--thin-installer", type=Path, required=True)
    p_run.add_argument("--channel", default="recommended")

    p_std = sub.add_parser("standard", help="Internal in-session standard-user entry point")
    p_std.add_argument("--stage", type=Path, required=True)
    p_std.add_argument("--exchange", type=Path, required=True)
    p_std.add_argument("--phase", required=True)

    args = parser.parse_args(argv)
    if args.command == "run":
        return run_host(args.prior_installer, args.thin_installer, args.channel)
    return run_standard(args.stage, args.exchange, args.phase)


if __name__ == "__main__":
    raise SystemExit(main())
