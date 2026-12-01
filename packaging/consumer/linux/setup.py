"""User-owned Linux installer entry; runs with the included bootstrap Python."""
from __future__ import annotations

import argparse
import html
import ipaddress
import json
import os
from pathlib import Path
import platform
import runpy
import shlex
import subprocess
import sys
from urllib.parse import urlsplit


def desktop_entry(launcher: Path, destination: Path):
    """Add a per-user shortcut; never replace a different existing entry."""
    if any(ord(char) < 32 or ord(char) == 127 for char in str(launcher)):
        raise ValueError("The installed launcher has an invalid path")
    # Desktop Exec is not a shell command. Escape its own quoted-argument and
    # field-code syntax rather than relying on shell quoting.
    command = str(launcher).replace("\\", "\\\\").replace('"', '\\"')
    command = command.replace("`", "\\`").replace("$", "\\$").replace("%", "%%")
    content = ("[Desktop Entry]\nType=Application\nName=Amplifier\n"
               "Comment=Open your local Amplifier host\n"
               f'Exec="{command}" open\nTerminal=false\n'
               "Icon=applications-development\nCategories=Development;\n")
    if destination.exists():
        if destination.is_symlink() or destination.read_text() != content:
            raise ValueError("An existing Amplifier shortcut differs; it was preserved")
        return str(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with destination.open("x") as stream:
        stream.write(content)
    destination.chmod(0o600)
    return str(destination)


def browser_guidance(result):
    """Offer the local public certificate without importing trust or private keys."""
    network = result["network"]
    origin = network["origin"]
    address = urlsplit(origin)
    if network.get("mode") == "retained-loopback-http":
        # Only the canonical retained loopback response omits CA metadata.
        # No certificate guide or trust-store work belongs to this address.
        if (set(network) != {"mode", "origin"} or address.scheme != "http" or not address.hostname
                or not ipaddress.ip_address(address.hostname).is_loopback
                or address.username is not None or address.password is not None
                or address.path or address.query or address.fragment
                or address.port is None or not 1 <= address.port <= 65535):
            raise ValueError("Setup did not return the existing local address")
        return None
    if "mode" in network or address.scheme != "https":
        raise ValueError("Setup did not return a supported connection address")
    root = Path(result["root"])
    folder = root / "browser-setup"
    folder.mkdir(mode=0o700, exist_ok=True)
    if folder.is_symlink():
        raise ValueError("The browser setup folder must be ordinary")
    home = Path(result["home"])
    certificate = Path(result["network"].get("caCertificate", home / "config/tls/ca.crt"))
    if certificate.resolve() != home / "config/tls/ca.crt":
        raise ValueError("The public certificate does not belong to this installation")
    selected = certificate.read_bytes()
    exported = folder / "amplifier-ca.crt"
    if exported.exists():
        if exported.is_symlink() or exported.read_bytes() != selected:
            raise ValueError("The earlier exported certificate differs; it was preserved")
    else:
        with exported.open("xb") as stream:
            stream.write(selected)
        exported.chmod(0o644)
    # Fingerprint is the ordinary TLS owner's certificate fingerprint, not a
    # hash of the PEM transport formatting. The guide is created on this host.
    fingerprint = result["network"]["caFingerprint"]
    guide = folder / "index.html"
    text = ("<!doctype html><meta charset=utf-8><title>Amplifier browser setup</title>"
            "<h1>Your Amplifier host uses HTTPS</h1><p>The host is installed. This installer has not changed your computer's certificate trust.</p>"
            '<p><a href="amplifier-ca.crt">Open or save this host’s public certificate</a> and use your operating system or browser certificate settings to trust it for websites. '
            "Your system may ask you to approve that change. Linux browsers differ in which certificate store they use.</p>"
            "<p>Compare the certificate’s SHA-256 fingerprint with this value before adding it:</p><pre>" + html.escape(fingerprint) + "</pre>"
            '<p><a href="' + html.escape(origin, quote=True) + '">Open Amplifier</a> after setup. Do not bypass a certificate warning. '
            "PWA installation is available when your browser accepts the secure connection.</p>"
            "<p>This file contains public certificate material only. It does not sign you in or establish that another device can reach this host.</p>")
    if guide.exists() and (guide.is_symlink() or guide.read_text() != text):
        raise ValueError("The existing browser setup guide differs; it was preserved")
    if not guide.exists():
        with guide.open("x") as stream:
            stream.write(text)
        guide.chmod(0o600)
    return {"guide": str(guide), "publicCertificate": str(exported), "caFingerprint": fingerprint,
            "trustChanged": False, "browserVerified": False}


def open_browser_setup(guide):
    """Show the existing local trust instructions before the HTTPS entry."""
    return open_browser(Path(guide).as_uri())


def open_browser(address):
    opened = subprocess.run([
        sys.executable, "-B", "-I", "-c",
        "import sys, webbrowser; sys.exit(0 if webbrowser.open(sys.argv[1]) else 1)",
        address], timeout=60)
    return opened.returncode == 0


def setup_action(python, base, request):
    """Call the canonical owner once; an unconfirmed effect is never replayed."""
    request_path = base / ("setup-" + request["action"] + ".json")
    with request_path.open("x") as stream:
        json.dump(request, stream)
    request_path.chmod(0o600)
    command = [str(python), "-B", "-I", "-m", "amplifier_web.consumer_setup", "--request", str(request_path)]
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=600)
        result = json.loads(completed.stdout.splitlines()[-1])
        if (not isinstance(result, dict) or type(result.get("schemaVersion")) is not int or result["schemaVersion"] != 1
                or type(result.get("ok")) is not bool):
            raise ValueError("Unknown setup response")
        if completed.returncode and result["ok"]:
            raise ValueError("Setup did not confirm completion")
        return result
    except (OSError, subprocess.TimeoutExpired, ValueError, IndexError):
        return {"schemaVersion": 1, "ok": False, "kind": "blocked", "status": "unknown",
                "root": request.get("destination") or request.get("operation", {}).get("root"),
                "operation": request.get("operation"),
                "message": "Setup did not confirm its result. Run this installer again to check saved progress before trying again."}


def perform_setup(python, base, selected, args, destination):
    """Discover before effects, confirm adoption once, and observe existing work."""
    discovered = setup_action(python, base, {"schemaVersion": 1, "action": "discover",
                                            "destination": str(destination)})
    if discovered.get("ok") is not True or discovered.get("kind") == "blocked":
        return discovered
    if discovered.get("operation"):
        observed = setup_action(python, base, {"schemaVersion": 1, "action": "observe",
                                              "operation": discovered["operation"]})
        if getattr(args, "restore_previous", False):
            return setup_action(python, base, {"schemaVersion": 1, "action": "rollback",
                                               "operation": discovered["operation"]})
        if (observed.get("ok") is True and observed.get("canActivate") is True
                and observed.get("status") in {"prepared", "waiting"}):
            print(observed.get("message") or "An earlier installation is ready to continue.")
            confirmed = args.continue_setup
            if not confirmed and sys.stdin.isatty():
                confirmed = input("Continue saved setup? [y/N] ").strip().lower() in {"y", "yes"}
            if confirmed:
                return setup_action(python, base, {"schemaVersion": 1, "action": "activate",
                                                   "operation": discovered["operation"]})
            return {**observed, "message": (observed.get("message") or "Setup is waiting.") +
                    " Run with --continue-setup when you are ready to continue."}
        return observed
    if getattr(args, "restore_previous", False):
        return {**discovered, "ok": False, "status": "waiting",
                "message": "No interrupted setup operation was found to restore. Your installation was kept."}
    kind = discovered.get("kind")
    if kind == "consumer":
        confirmed = getattr(args, "repair", False)
        if not confirmed and sys.stdin.isatty():
            print("Setup will replace Amplifier's program files and keep your chats, settings and address.")
            confirmed = input("Update or repair this installation? [y/N] ").strip().lower() in {"y", "yes"}
        if not confirmed:
            discovered["message"] = "Your installation was kept. Run this installer with --repair to replace its program files and keep your chats."
            return discovered
    if kind not in {"fresh", "script", "consumer"}:
        raise ValueError("Setup could not identify this installation")
    if args.continue_setup:
        return {**discovered, "ok": False, "status": "waiting",
                "message": "No saved setup was found. Run without --continue-setup to begin."}
    if kind == "fresh" and args.adopt_existing:
        return {**discovered, "ok": False, "status": "waiting",
                "message": "No existing installation was found. Run without --adopt-existing to create one."}
    if kind != "consumer" and getattr(args, "repair", False):
        return {**discovered, "ok": False, "status": "waiting",
                "message": "No completed full installation was found. Run without --repair to install or adopt it."}
    privacy = discovered.get("sharedFolderPrivacy")
    private_confirmed = getattr(args, "make_shared_private", False)
    if privacy and not private_confirmed:
        print("Setup found your existing Amplifier installation and will update it, keeping its chats, settings and address.")
        print("The Amplifier folder " + privacy["path"] + " currently lets other accounts change its contents.")
        print("Setup can make only this folder private to your account. Its files and ownership will stay unchanged.")
        if not sys.stdin.isatty():
            return {**discovered, "ok": False, "status": "waiting",
                    "message": "Run with --adopt-existing --make-shared-private to confirm this permission change and installation."}
        private_confirmed = input("Make this Amplifier folder private and continue? [y/N] ").strip().lower() in {"y", "yes"}
        if not private_confirmed:
            return {**discovered, "ok": False, "status": "waiting", "message": "Setup was cancelled. Your permissions and files were kept."}
    if kind == "script" and not args.adopt_existing and not (privacy and private_confirmed):
        print("An existing Amplifier installation was found at " + str(discovered.get("home", destination)) + ".")
        print("Setup will keep its conversations, settings, workspace and address.")
        if not sys.stdin.isatty():
            return {**discovered, "ok": False, "status": "waiting",
                    "message": "Run with --adopt-existing to confirm keeping and adopting this installation."}
        if input("Continue with this installation? [y/N] ").strip().lower() not in {"y", "yes"}:
            return {**discovered, "ok": False, "status": "waiting", "message": "Setup was cancelled. Your installation was kept."}
    request = {"schemaVersion": 1, "action": "prepare", "archive": str(base / "host.zip"),
               "destination": str(destination), "delivery": selected["delivery"],
               "revision": selected["revision"], "version": selected["version"],
               "target": selected["target"], "selection": discovered.get("selection")}
    if privacy and private_confirmed:
        request["makeSharedPrivate"] = True
    if args.foreground or args.no_start:
        request["startup"] = False
    elif kind == "fresh":
        request["startup"] = True
    # Script adoption lets the owner retain the discovered running/stopped
    # choice. A wrapper's default must not revive an already stopped service.
    if args.port is not None:
        request["port"] = args.port
    prepared = setup_action(python, base, request)
    if prepared.get("ok") is True and prepared.get("status") == "prepared" and prepared.get("operation"):
        return setup_action(python, base, {"schemaVersion": 1, "action": "activate",
                                           "operation": prepared["operation"]})
    return prepared


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install the included Amplifier host for your Linux account.")
    parser.add_argument("--destination", type=Path, help="Private installation folder (default: ~/.local/share/amplifier-host)")
    parser.add_argument("--headless", action="store_true", help="No browser or desktop shortcut")
    parser.add_argument("--foreground", action="store_true", help="Run in this terminal without background registration")
    parser.add_argument("--no-start", action="store_true", help="Install only; do not start a service or host")
    parser.add_argument("--no-open", action="store_true", help="Do not open the browser")
    parser.add_argument("--adopt-existing", action="store_true", help="Keep and adopt the detected script installation without another prompt")
    parser.add_argument("--repair", action="store_true", help="Replace the detected full installation's program files, keeping chats and settings")
    parser.add_argument("--restore-previous", action="store_true", help="Restore the previous program after interrupted setup; keep Amplifier stopped and chats unchanged")
    parser.add_argument("--make-shared-private", action="store_true", help="Confirm making the recognized Amplifier shared folder private; contents and ownership stay unchanged")
    parser.add_argument("--continue-setup", action="store_true", help="Continue an earlier setup that is confirmed ready to continue")
    parser.add_argument("--windows-sign-in", action="store_true",
                        help="In WSL, keep this host available after Windows sign-in; not before sign-in")
    parser.add_argument("--port", type=int, help="Address for a new installation; existing installations keep their address")
    parser.add_argument("--result", type=Path, help="Write a finite setup result to this new file")
    args = parser.parse_args(argv)
    if sys.platform != "linux" or os.getuid() == 0:
        raise ValueError("Run the Linux installer as your regular account, without sudo")
    if args.foreground and args.no_start:
        raise ValueError("Choose either foreground operation or installation without starting")
    if sum((args.repair, args.restore_previous, args.continue_setup)) > 1:
        raise ValueError("Choose repair, continue setup, or restore the previous program")
    if args.make_shared_private and not args.adopt_existing:
        raise ValueError("Use --make-shared-private with --adopt-existing to confirm updating this installation")
    if args.windows_sign_in and (args.foreground or args.no_start or not os.environ.get("WSL_DISTRO_NAME")):
        raise ValueError("Windows sign-in startup requires WSL background operation, not foreground or no-start")
    if args.port is not None and not 1 <= args.port <= 65535:
        raise ValueError("Choose a port from 1 to 65535")
    base = Path(__file__).resolve().parent
    selected = json.loads((base / "delivery.json").read_bytes())
    architecture = {"arm64": "aarch64", "amd64": "x86_64"}.get(platform.machine().lower(), platform.machine().lower())
    if selected["target"] != "linux-" + architecture:
        raise ValueError("This download is for another kind of computer")
    destination = (args.destination or Path.home() / ".local/share/amplifier-host").expanduser().absolute()
    if any(ord(char) < 32 or ord(char) == 127 for char in str(destination)):
        raise ValueError("The installation folder has an invalid path")
    # The verifier is copied byte-for-byte from the selected host bundle by the
    # producer. It remains the only archive/inventory owner used by this wrapper.
    bundles = runpy.run_path(str(base / "consumer_bundles.py"))
    staged = bundles["stage_archive"](base / "host.zip", base / "verified-host",
        expected_archive_sha256=selected["delivery"]["sha256"],
        expected_sha256=selected["delivery"]["manifestSha256"], target=selected["target"])
    result = perform_setup(staged["python"], base, selected, args, destination)
    result["installer"] = "linux-user-self-extracting"
    installed = result.get("ok") is True and (result.get("status") == "ready" or (
        result.get("status") == "installed" and result.get("service", {}).get("requested") is False))
    if installed:
        guidance = browser_guidance(result)
        if guidance is not None:
            result["browserSetup"] = guidance
        launcher = Path(result["launcher"])
        if args.windows_sign_in and result["service"].get("ready") is not True:
            result["windowsStartup"] = {"registered": False, "outcome": "not-requested"}
            result["ok"] = False
            result["message"] = "The host is installed and remains stopped. Start it before enabling Windows sign-in startup."
        elif args.windows_sign_in:
            try:
                startup = subprocess.run([str(launcher), "--consumer-wsl-startup", "register"],
                                         capture_output=True, text=True, timeout=90)
                if startup.returncode or len(startup.stdout) > 131072:
                    raise ValueError("Windows startup did not confirm registration")
                confirmed = json.loads(startup.stdout.splitlines()[-1])
                if confirmed.get("schemaVersion") != 1 or confirmed.get("registered") is not True:
                    raise ValueError("Windows startup returned no confirmed registration")
                result["windowsStartup"] = confirmed
            except (OSError, subprocess.TimeoutExpired, ValueError, IndexError, AttributeError):
                result["windowsStartup"] = {"registered": None, "outcome": "unknown"}
                result["ok"] = False
                result["message"] = "The host is installed. Windows sign-in startup needs inspection before retrying."
        if not args.headless:
            data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            if not data.is_absolute():
                raise ValueError("The desktop data folder must be absolute")
            result["shortcut"] = desktop_entry(launcher, data / "applications/amplifier-unified.desktop")
        if result["service"].get("ready") is True and not (args.headless or args.no_open or args.foreground or args.no_start):
            result["browserLaunchRequested"] = (open_browser_setup(guidance["guide"]) if guidance is not None
                                                 else open_browser(result["network"]["origin"]))
            result["browserEntry"] = "setup-guide" if guidance is not None else "local-address"
        if guidance is not None:
            result["browserTrustVerified"] = False
        print("Amplifier is installed. " + ("The background host is ready." if result["service"].get("ready") else "Start it when you are ready."))
        print("Address: " + result["network"]["origin"])
        if guidance is not None:
            print("Browser trust is a separate operating-system step; this installer has not changed the system trust store.")
            print("Browser setup guide: " + guidance["guide"])
        print("Launch again: " + shlex.quote(str(launcher)))
        if args.windows_sign_in and result["windowsStartup"].get("registered") is True:
            print("Windows sign-in startup keeps this WSL host available while you are signed in. It does not run before sign-in.")
            print("Stopping the distro or Linux service ends that run; Amplifier does not start it again automatically.")
        elif args.windows_sign_in:
            print(result["message"], file=sys.stderr)
    else:
        print(result.get("message") or result.get("service", {}).get("message") or "Amplifier setup needs attention.", file=sys.stderr)
        print("Your installed files and setup evidence are preserved.", file=sys.stderr)
    if args.result:
        with args.result.expanduser().absolute().open("x") as stream:
            json.dump(result, stream, indent=2)
            stream.write("\n")
    print(json.dumps(result, sort_keys=True))
    if not installed or result.get("ok") is not True:
        return 1
    if (args.foreground and result.get("status") == "installed"
            and result.get("service", {}).get("requested") is False):
        command = [result["launcher"]]
        if args.headless or args.no_open:
            command.append("--no-open")
        command.append("serve")
        return subprocess.run(command).returncode
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        print("Amplifier setup: " + str(error), file=sys.stderr)
        raise SystemExit(1)
