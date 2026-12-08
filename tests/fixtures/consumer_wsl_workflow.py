"""Keep a hosted WSL API credential private and outside uploaded evidence."""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import sys


def native():
    source = Path(__file__).resolve().parents[2] / "amplifier_web/windows_files.py"
    spec = importlib.util.spec_from_file_location("consumer_wsl_private_files", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def owner():
    if (sys.platform != "win32" or os.environ.get("GITHUB_ACTIONS") != "true"
            or os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("AMPLIFIER_CONSUMER_WSL_TRIAL") != "hosted-disposable"):
        raise RuntimeError("Use the explicitly opted-in disposable hosted Windows runner")
    run, attempt = os.environ.get("GITHUB_RUN_ID", ""), os.environ.get("GITHUB_RUN_ATTEMPT", "")
    if not re.fullmatch(r"[0-9]+", run) or not re.fullmatch(r"[0-9]+", attempt):
        raise ValueError("Use the workflow's original run and attempt identity")
    # RUNNER_TEMP's existing ancestors can belong to a separate runner account.
    # Use the native fixtures' checked per-account TEMP, never repair its ACLs
    # or retry under an unvalidated parent after the private boundary refuses.
    from manual_app_handoff_native import canonical_temp
    temporary = canonical_temp()
    return temporary / ("consumer-wsl-private-" + run + "-" + attempt), run, attempt


def cleanup():
    folder, run, attempt = owner()
    if not folder.exists():
        return
    files = native()
    with files.directory(folder, owned_root=folder) as private:
        raw = private.read_private("cleanup.json", limit=8192)
        receipt = json.loads(raw)
        if (receipt.get("run") != run or receipt.get("attempt") != attempt
                or receipt.get("sid") != files.current_process_sid()
                or set(receipt) != {"run", "attempt", "sid", "connectionSha256"}
                or not re.fullmatch(r"[a-f0-9]{64}", receipt.get("connectionSha256", ""))):
            raise ValueError("The private credential belongs to another workflow operation")
        try:
            private.remove_private("connection.json", receipt["connectionSha256"])
        except FileNotFoundError:
            pass  # Original creation may have failed before publishing the key.
        private.remove_private("cleanup.json", hashlib.sha256(raw).hexdigest())
    folder.rmdir()  # Only the now-empty exact owned directory; never a tree walk.


def run(args):
    # Do not let the original secret reach wsl.exe or any ordinary child process.
    key = os.environ.pop("CONSUMER_QUALIFICATION_OPENAI_API_KEY", "")
    folder, identity, attempt = owner()
    if args.upgrade_closure_only and (args.live_api or args.startup_lifecycle
                                     or args.legacy_version or args.legacy_revision):
        raise ValueError("Upgrade closure qualification excludes live API, startup and legacy migration cases")
    connection = None
    if args.live_api:
        if not key.strip() or len(key) > 16384 or "\0" in key:
            raise ValueError("Live API qualification requires the configured private workflow key")
        if args.host_artifact is None:
            raise ValueError("Live API qualification requires the exact host artifact")
        if args.legacy_version and (not isinstance(args.legacy_revision, str)
                or not re.fullmatch(r"[a-f0-9]{40}", args.legacy_revision)):
            raise ValueError("Live API migration requires the exact legacy revision")
        if folder.is_relative_to(args.output.resolve()):
            raise ValueError("The private connection must be outside uploaded evidence")
        if folder.exists():
            raise RuntimeError("Inspect the original private credential operation before retrying")
        content = json.dumps({"apiKey": key.strip(), "baseUrl": "https://api.openai.com/v1",
                              "model": "gpt-6.2-sol"}).encode()
        del key
        files = native()
        receipt = {"run": identity, "attempt": attempt, "sid": files.current_process_sid(),
                   "connectionSha256": hashlib.sha256(content).hexdigest()}
        try:
            from manual_app_handoff_native import token_user_default_owner
            # Hosted runners are elevated. Limit the existing fixture policy
            # to creation and restore it before any guest process or cleanup.
            with token_user_default_owner():
                with files.directory(folder, owned_root=folder, create=True) as private:
                    private.publish_private("cleanup.json", json.dumps(receipt).encode())
                    private.publish_private("connection.json", content)
            connection = folder / "connection.json"
        except BaseException:
            if folder.exists():
                cleanup()
            raise
        finally:
            del content
    else:
        del key
    try:
        from consumer_wsl_boot import main
        return main(args.output, args.host_artifact, args.startup_lifecycle, args.legacy_version,
                    connection, args.legacy_revision, args.baseline_artifact,
                    upgrade_closure_only=args.upgrade_closure_only)
    finally:
        if connection is not None:
            cleanup()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--host-artifact", type=Path)
    parser.add_argument("--baseline-artifact", type=Path)
    parser.add_argument("--upgrade-closure-only", action="store_true",
                        help="Require the baseline and declaration; omit repair and other journeys")
    parser.add_argument("--startup-lifecycle", action="store_true")
    parser.add_argument("--legacy-version")
    parser.add_argument("--legacy-revision")
    parser.add_argument("--live-api", action="store_true")
    selected = parser.parse_args()
    if selected.cleanup:
        cleanup()
    else:
        raise SystemExit(run(selected))
