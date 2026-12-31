"""Install and link Amplifier on another Linux computer over the person's own SSH (#2393 Phase 1B).

Discovery, probe and plan only read. Apply needs a single-use plan token and a
person: an agent's apply waits for the signed-in owner's ``approval.respond``.
The host ``ssh`` client does authentication; no SSH key is read or stored. The
link offer stays in memory. Plans and operations do not survive a host restart.

The scope is Install & Link (status-only links), not remote session execution.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import tempfile
import threading
import time
import uuid
import zipfile
from typing import NamedTuple
from urllib.parse import urlsplit

from . import __version__
from .deployment import is_loopback, validate_origin
from .errors import AppError

CHANNEL_ALIASES = {"stable": "recommended"}
# The first release with the offer command, linger check and fresh rollback.
MIN_REMOTE_VERSION = (0, 145, 39)
REMOTE_PORT = 8941
PLAN_TTL = 600
MAX_PLANS = 32
MAX_OPERATIONS = 20
MAX_CANDIDATES = 200
MAX_OUTPUT = 2 * 1024 * 1024
INSTALL_TIMEOUT = 3600
APPROVAL_PREFIX = "remote-install:"
HOST_KEY_ALIAS = "amplifier-remote-install"
SCOPE_NOTE = ("Install & Link only: you can check whether the other computer is online. "
              "Running chats or work there is not part of this.")
ARCHITECTURES = {"x86_64": "x86_64", "amd64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}

# The same modules scripts/package_consumer_bootstrap.py packages; a test holds them equal.
BOOTSTRAP_MODULES = ("release_channels", "consumer_composition", "consumer_bundles", "consumer_online",
                     "update_diagnostics", "windows_files")
# Linux rows of packaging/consumer/python/lock.json (not shipped in the wheel); a test holds them equal.
_PYTHON_BASE = "https://github.com/astral-sh/python-build-standalone/releases/download/20261110/"
PYTHON = {
    "x86_64": (_PYTHON_BASE + "cpython-3.13.18%2B20261110-x86_64-unknown-linux-gnu-install_only.tar.gz",
               "50c774f6674740739f791c05a9177ed03e2fe02abebda9bca3512eb7309b37cc"),
    "aarch64": (_PYTHON_BASE + "cpython-3.13.18%2B20261110-aarch64-unknown-linux-gnu-install_only.tar.gz",
                "d25a65036d5e149db902fa52ad65878d0c00e9301360ec197832f99063087e9e"),
}

HOST_KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384",
                  "ecdsa-sha2-nistp521", "ssh-rsa")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,251}[A-Za-z0-9_])?")
_USER = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]{0,31}")
_FINGERPRINT = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
_LAUNCHER_NAMES = {"amplifier", "amplifier-unified"}
_SECRETS = (
    re.compile(r"amp-link-v1\.[A-Za-z0-9_-]*"),
    re.compile(r"-----BEGIN[^\n-]*PRIVATE KEY-----.*?(?:-----END[^\n-]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"(?i)\b(?:authorization|proxy-authorization|cookie|set-cookie)\b\s*[:=][^\n]*"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bali_[A-Za-z0-9_-]+"),
)


def definitions(schema, string):
    target = {**string(253), "minLength": 1}
    connection = {"target": target, "user": string(32),
                  "port": {"type": "integer", "minimum": 1, "maximum": 65535}}
    fingerprint = {"type": "string", "pattern": "^SHA256:[A-Za-z0-9+/]{43}$"}
    mode = {"enum": ["install_and_link", "link_only"]}
    origin = {**string(300), "minLength": 1}
    return {
        "remoteInstall.discover": (
            "List other computers you could link, from read-only `tailscale status` and the Host names in "
            "~/.ssh/config. Already linked computers are marked. Connects to nothing and reads no SSH keys.",
            schema({})),
        "remoteInstall.probe": (
            "Read-only SSH check of one computer: host key, platform, linger, and whether Amplifier is already "
            "installed. Changes nothing. An unknown host key is not connected to unless you give its expected "
            "knownHostKeySha256 or set acceptNewHostKey.",
            schema({**connection, "knownHostKeySha256": fingerprint,
                    "acceptNewHostKey": {"type": "boolean"}}, ["target"])),
        "remoteInstall.plan": (
            "Read-only plan to install and link (or only link) one computer. Pins the host key and the release, "
            "and returns a single-use confirmationToken valid for 10 minutes plus the exact arguments for "
            "remoteInstall.apply. An existing installation is only linked, never overwritten. trustNewHostKey "
            "is needed only for a host key that is not yet known; check the fingerprint first.",
            schema({**connection, "mode": mode,
                    "channel": {"enum": ["stable", "recommended", "preview", "experimental"]},
                    "publicOrigin": origin, "knownHostKeySha256": fingerprint,
                    "trustNewHostKey": {"type": "boolean"}}, ["target"])),
        "remoteInstall.apply": (
            "Carry out a reviewed plan. Pass plan.apply exactly. Changes another computer, so a person must "
            "approve: an agent's call shows an approval request and starts nothing until the person allows it. "
            "Returns an operationId; read progress with remoteInstall.status. The token works once.",
            schema({**connection, "mode": mode, "confirmationToken": {**string(100), "minLength": 1},
                    "hostKeySha256": fingerprint, "publicOrigin": origin, "recipeVersion": string(40),
                    "recipeSha256": {"type": "string", "pattern": "^[a-f0-9]{64}$"}},
                   ["confirmationToken", "target", "mode", "hostKeySha256", "publicOrigin"])),
        "remoteInstall.status": (
            "Read one remote install operation, or the most recent ones. Read-only; secrets are never included.",
            schema({"operationId": string(32), "limit": {"type": "integer", "minimum": 1,
                                                         "maximum": MAX_OPERATIONS}}, [])),
    }


def sanitize(text, limit=600):
    """Bounded display text with no link offers, keys or auth headers."""
    value = str(text or "")
    for pattern in _SECRETS:
        value = pattern.sub("[redacted]", value)
    value = "".join(char if char.isprintable() else " " for char in value).strip()
    return value[:limit]


def _refuse(message, code, status=409):
    return AppError(message, status, code="remote_install_" + code)


def validate_target(value):
    """A host name, SSH alias or IP address; never an option, user@host or shell text."""
    if isinstance(value, str):
        if _HOST.fullmatch(value):
            return value
        if ":" in value and "%" not in value:
            try:
                return str(ipaddress.IPv6Address(value))
            except ValueError:
                pass
    raise _refuse("Use a host name, SSH host alias or IP address.", "invalid_target", 400)


def _destination(args):
    target = validate_target(args.get("target"))
    user, port = args.get("user"), args.get("port")
    if user is not None and (not isinstance(user, str) or not _USER.fullmatch(user)):
        raise _refuse("Use a plain account name.", "invalid_target", 400)
    if port is not None and (type(port) is not int or not 1 <= port <= 65535):
        raise _refuse("The SSH port must be from 1 to 65535.", "invalid_target", 400)
    return target, user, port


def _version(value):
    if isinstance(value, str) and re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", value):
        return tuple(map(int, value.split(".")))
    return None


def fingerprint(blob):
    digest = hashlib.sha256(base64.b64decode(blob, validate=True)).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


class Completed(NamedTuple):
    returncode: int
    stdout: str
    stderr: str


async def _tail(stream):
    """Read to the end, never holding more than the last MAX_OUTPUT bytes."""
    data = bytearray()
    while chunk := await stream.read(65536):
        data += chunk
        del data[:-MAX_OUTPUT]
    return data


async def _feed(stream, data):
    try:
        stream.write(data)
        await stream.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # The exit status tells why the tool stopped reading.
    finally:
        stream.close()


async def _reap(process):
    """Kill and drain, so unread output cannot keep the wait open."""
    with contextlib.suppress(ProcessLookupError):
        process.kill()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(asyncio.gather(_tail(process.stdout), _tail(process.stderr), process.wait()), 5)


async def run_process(argv, *, input=None, timeout=30):
    """Run one host tool without a shell. 127 means absent, 124 means it timed out."""
    executable = shutil.which(argv[0])
    if executable is None:
        return Completed(127, "", f"{argv[0]} was not found")
    try:
        process = await asyncio.create_subprocess_exec(
            executable, *argv[1:], stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "SSH_ASKPASS_REQUIRE": "never"})
    except OSError:
        return Completed(126, "", f"{argv[0]} could not be started")
    async def exchange():
        feed = (_feed(process.stdin, input),) if input is not None else ()
        out, err, *_ = await asyncio.gather(_tail(process.stdout), _tail(process.stderr), *feed)
        await process.wait()
        return out, err

    try:
        out, err = await asyncio.wait_for(exchange(), timeout)
    except TimeoutError:
        await _reap(process)
        return Completed(124, "", "timed out")
    except asyncio.CancelledError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        raise
    return Completed(process.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))


async def tcp_reachable(host, port):
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
    except (OSError, TimeoutError, UnicodeError):
        return False
    writer.close()
    return True


def resolve_recipe(channel, platform_target):
    from . import release_channels
    return release_channels.resolve(channel, platform_target=platform_target)


def build_bootstrap():
    """The setup zipapp from this installation's own sources, byte-for-byte repeatable."""
    package = Path(__file__).resolve().parent
    contents = {f"amplifier_web/{name}.py": (package / f"{name}.py").read_text(encoding="utf-8").encode()
                for name in BOOTSTRAP_MODULES}
    license_file = package.parent / "LICENSE"
    contents.update({
        "amplifier_web/__init__.py": b"",
        "__main__.py": (b"import sys\nif sys.version_info < (3, 13):\n"
                        b"    raise SystemExit('Amplifier setup requires its Python 3.13 bootstrap.')\n"
                        b"from amplifier_web.consumer_online import main\nraise SystemExit(main())\n"),
        "LICENSE": (license_file.read_text(encoding="utf-8").encode() if license_file.is_file()
                    else b"MIT License: https://github.com/microsoft/amplifier-unified/blob/main/LICENSE\n"),
        "bootstrap.json": (json.dumps({"schemaVersion": 1, "version": __version__,
                                       "pythonMinimum": "3.13"}, sort_keys=True) + "\n").encode(),
    })
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(contents.items()):
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return output.getvalue()


# Fixed remote scripts. Only validated, shlex-quoted values are substituted.
_PREFIX = r'''p() { printf 'AMPRI %s=%s\n' "$1" "$2"; }
export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
'''

PROBE_SCRIPT = _PREFIX + r'''p os "$(uname -s)"
p arch "$(uname -m)"
p user "$(id -un)"
p home "$HOME"
if systemctl --user show-environment >/dev/null 2>&1; then p systemd yes; else p systemd no; fi
p linger "$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null)"
consumer_home=
for root in "$HOME/.local/share/amplifier" "$HOME/.local/share/amplifier-unified" "$HOME/.local/share/amplifier-host"; do
  [ -e "$root" ] || continue
  [ -n "$(ls -A "$root" 2>/dev/null)" ] || continue
  p root "$root"
  for l in "$root/bin/amplifier" "$root/bin/amplifier-unified"; do [ -x "$l" ] && p consumer_launcher "$l"; done
  py="$root/bootstrap/python/bin/python3.13"
  if [ -f "$root/consumer-installation.json" ] && [ -x "$py" ]; then
    facts=$("$py" -I -B -c 'import json,os,sys
v=json.load(open(sys.argv[1]))
print(v.get("version",""));print(v.get("phase",""));print((v.get("paths") or {}).get("home") or os.path.join(sys.argv[2],"app"))' "$root/consumer-installation.json" "$root" 2>/dev/null) && {
      p version "$(printf '%s\n' "$facts" | sed -n 1p)"
      p phase "$(printf '%s\n' "$facts" | sed -n 2p)"
      [ -n "$consumer_home" ] || consumer_home=$(printf '%s\n' "$facts" | sed -n 3p)
    }
  fi
  [ -n "$consumer_home" ] || consumer_home="$root/app"
done
data=
unit="$HOME/.config/systemd/user/amplifier-unified.service"
if [ -e "$unit" ]; then
  p unit yes
  p exec "$(sed -n 's/^ExecStart=//p' "$unit" | head -n 1)"
  p service "$(systemctl --user is-active amplifier-unified.service 2>/dev/null)"
  data=$(sed -n 's/^ExecStart=.* --data-dir \([^ ]*\) .*/\1/p' "$unit" | head -n 1 | tr -d "\"'")
fi
[ -e "$HOME/.amplifier-unified" ] && p data_home "$HOME/.amplifier-unified"
for l in "$HOME/.local/bin/amplifier-unified" "$HOME/.local/share/uv/tools/amplifier-unified/bin/amplifier" "$HOME/.local/share/uv/tools/amplifier-unified/bin/amplifier-unified"; do
  [ -x "$l" ] && p script_launcher "$l"
done
[ -n "$data" ] || data=$consumer_home
[ -n "$data" ] || data="$HOME/.amplifier-unified"
[ -f "$data/config/server.yaml" ] && p config "$(head -c 65536 "$data/config/server.yaml" | base64 | tr -d '\n')"
if command -v tailscale >/dev/null 2>&1; then
  p tailscale "$(tailscale status --self --peers=false --json 2>/dev/null | tr -d '\n' | head -c 65536)"
fi
p done 1
'''

LINGER_SCRIPT = _PREFIX + r'''u=$(id -un)
linger() { [ "$(loginctl show-user "$u" -p Linger 2>/dev/null)" = "Linger=yes" ]; }
linger || loginctl --no-ask-password enable-linger "$u" >/dev/null 2>&1
if linger; then p linger yes; else p linger no; fi
'''

_INSTALL_SCRIPT = _PREFIX + r'''umask 077
d=$(mktemp -d "${TMPDIR:-/tmp}/amplifier-remote.XXXXXXXX") || { p error tmp; exit 3; }
trap 'rm -rf -- "$d"' EXIT
trap 'exit 130' HUP INT TERM
cat > "$d/bootstrap.pyz" || { p error transfer; exit 3; }
[ "$(sha256sum "$d/bootstrap.pyz" | cut -d ' ' -f 1)" = @SHA@ ] || { p error checksum; exit 3; }
py=
for c in python3.13 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -I -B -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 13) else 1)' 2>/dev/null; then
    py=$(command -v "$c"); break
  fi
done
if [ -z "$py" ]; then
  case "$(uname -m)" in
    x86_64|amd64) url=@X86_URL@; sum=@X86_SUM@ ;;
    aarch64|arm64) url=@ARM_URL@; sum=@ARM_SUM@ ;;
    *) p error arch; exit 3 ;;
  esac
  command -v curl >/dev/null 2>&1 || { p error curl; exit 3; }
  curl -q --proto '=https' --proto-redir '=https' --tlsv1.2 --fail --location --silent --show-error --url "$url" --output "$d/python.tar.gz" || { p error download; exit 3; }
  [ "$(sha256sum "$d/python.tar.gz" | cut -d ' ' -f 1)" = "$sum" ] || { p error python_checksum; exit 3; }
  tar -xzf "$d/python.tar.gz" -C "$d" || { p error python; exit 3; }
  py="$d/python/bin/python3.13"
fi
"$py" -I -B "$d/bootstrap.pyz" --channel @CHANNEL@ --recipe-sha256 @RECIPE@ --fresh-only --rollback-failed-install --yes --no-open --json </dev/null
p exit "$?"
'''

def install_script(*, sha256, channel, recipe_sha256):
    values = {"SHA": sha256, "CHANNEL": channel, "RECIPE": recipe_sha256,
              "X86_URL": PYTHON["x86_64"][0], "X86_SUM": PYTHON["x86_64"][1],
              "ARM_URL": PYTHON["aarch64"][0], "ARM_SUM": PYTHON["aarch64"][1]}
    return re.sub(r"@([A-Z0-9_]+)@", lambda match: shlex.quote(values[match[1]]), _INSTALL_SCRIPT)


def _fields(text):
    values = {}
    for line in text.splitlines():
        if line.startswith("AMPRI ") and "=" in line:
            key, value = line[6:].split("=", 1)
            values.setdefault(key, []).append(value)
    return values


def _json_line(text, key):
    for line in reversed(text.splitlines()):
        if line.lstrip().startswith("{"):
            try:
                value = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(value, dict) and key in value:
                return value
    return None


def _ssh_failure(result):
    """A classified cause; remote output is never passed through."""
    text = result.stderr
    if result.returncode == 127 and "was not found" in text:
        return "ssh_unavailable", "The ssh program was not found on this computer."
    if result.returncode == 124:
        return "timeout", "The computer did not answer in time."
    if "Host key verification failed" in text or "IDENTIFICATION HAS CHANGED" in text:
        return "host_key_mismatch", "The host key did not match the expected key."
    if "Permission denied" in text:
        return "auth_failed", ("SSH sign-in was refused. Set up key or Tailscale SSH sign-in that needs no "
                               "password, then try again.")
    if re.search(r"Could not resolve|Connection refused|timed out|No route|unreachable", text):
        return "unreachable", "The computer could not be reached over SSH."
    if "is not recognized" in text or "CommandNotFoundException" in text:
        return "windows", "This looks like Windows, which is not supported yet."
    return "ssh_failed", "The SSH check did not complete."


def _launcher(value):
    if (isinstance(value, str) and value.startswith("/") and len(value) < 4096 and value.isprintable()
            and value.rsplit("/", 1)[-1] in _LAUNCHER_NAMES):
        return value
    return None


def _unsupported(os_name):
    if os_name == "Darwin":
        return "macOS is planned for Phase 2: unattended setup needs a signed-in desktop session."
    if os_name == "Windows":
        return ("Windows is planned for Phase 2: silent setup waits for signed installers "
                "(microsoft/amplifier-unified#1917).")
    return "Only Linux on x86_64 or aarch64 is supported."


def read_ssh_hosts(path):
    """Host aliases and their HostName from one ssh config. No Include, key or other file is read."""
    hosts, includes = {}, False
    path = Path(path)
    try:
        if not path.is_file() or path.resolve().name.startswith("id_") or path.stat().st_size > 256 * 1024:
            return hosts, False, False
        text = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return hosts, False, False
    if "PRIVATE KEY-----" in text:
        return hosts, False, False
    current = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*)(?:\s*=\s*|\s+)(.*)", line)
        if not match:
            continue
        keyword = match[1].lower()
        if keyword == "match":
            current = []
        elif keyword == "include":
            includes = True
        elif keyword == "host":
            try:
                names = shlex.split(match[2], comments=True)
            except ValueError:
                names = []
            current = [name for name in names if _HOST.fullmatch(name)]
            for name in current:
                hosts.setdefault(name, None)
        elif keyword == "hostname":
            value = match[2].strip().strip('"')
            for name in current:
                if hosts[name] is None and _HOST.fullmatch(value):
                    hosts[name] = value
    return hosts, True, includes


def parse_tailscale(text):
    try:
        peers = json.loads(text).get("Peer") or {}
        rows = list(peers.values())
    except (ValueError, AttributeError, RecursionError):
        return None
    result = []
    for peer in rows:
        if not isinstance(peer, dict):
            continue
        dns = str(peer.get("DNSName") or "").rstrip(".").lower()
        name = str(peer.get("HostName") or "")
        host = dns or name.lower()
        if not _HOST.fullmatch(host):
            continue
        addresses = peer.get("TailscaleIPs")
        result.append({"host": host, "dnsName": dns or None, "name": sanitize(name, 100) or host,
                       "os": sanitize(peer.get("OS"), 40) or None,
                       "online": peer.get("Online") if isinstance(peer.get("Online"), bool) else None,
                       "addresses": [a for a in addresses if isinstance(a, str)] if isinstance(addresses, list) else []})
    return result


class RemoteInstaller:
    """Plans and bounded operations for one host process. Every external effect has a seam."""

    def __init__(self, links, *, runner=run_process, ssh_config=None, recipe=resolve_recipe,
                 bootstrap=build_bootstrap, reachable=tcp_reachable, spawn=asyncio.create_task, clock=time.time):
        self.links = links
        self.runner = runner
        self.ssh_config = Path(ssh_config) if ssh_config else None
        self.recipe = recipe
        self.bootstrap = bootstrap
        self.reachable = reachable
        self.spawn = spawn
        self.clock = clock
        self.plans = {}
        self.approvals = {}
        self.operations = {}
        self.tasks = {}
        self._lock = threading.Lock()

    # Discovery

    def _outgoing(self):
        try:
            rows = self.links.list(outgoing_only=True)["links"]
        except AppError:
            return None
        return [row for row in rows if not row["revoked"]]

    async def discover(self):
        status = await self.runner(["tailscale", "status", "--json"], timeout=10)
        peers = parse_tailscale(status.stdout) if status.returncode == 0 else None
        path = self.ssh_config or Path.home() / ".ssh" / "config"
        hosts, read, includes = read_ssh_hosts(path)
        candidates, names = [], []
        for peer in peers or []:
            row = {"host": peer["host"], "source": "tailscale", "displayName": peer["name"]}
            if peer["dnsName"]:
                row["tailscaleDnsName"] = peer["dnsName"]
            row.update({key: peer[key] for key in ("os", "online") if peer[key] is not None})
            candidates.append(row)
            names.append({peer["host"], peer["host"].split(".")[0], *peer["addresses"]})
        for alias, hostname in hosts.items():
            wanted = (hostname or alias).lower().rstrip(".")
            index = next((i for i, known in enumerate(names) if wanted in known), None)
            if index is not None and "sshAlias" not in candidates[index]:
                candidates[index].update(source="both", sshAlias=alias, host=alias)
                names[index] |= {alias.lower(), wanted}
                continue
            candidates.append({"host": alias, "source": "ssh_config", "displayName": alias, "sshAlias": alias})
            names.append({alias.lower(), wanted})
        links = self._outgoing()
        for row, known in zip(candidates, names):
            link = next((item for item in links or []
                         if (urlsplit(item["origin"] or "").hostname or "") in known), None)
            row["alreadyLinked"] = link is not None
            if link:
                row.update(linkedInstanceId=link["instanceId"], label=urlsplit(link["origin"]).hostname)
        return {"candidates": candidates[:MAX_CANDIDATES], "truncated": len(candidates) > MAX_CANDIDATES,
                "tailscaleAvailable": peers is not None, "sshConfigRead": read,
                "sshConfigIncludesSkipped": includes, "linkedInstancesAvailable": links is not None}

    # SSH

    def _ssh_base(self, user, port):
        return [*(("-l", user) if user else ()), *(("-p", str(port)) if port else ())]

    async def _resolve(self, target, user, port):
        """What this computer's ssh would connect to (``ssh -G`` sends nothing)."""
        result = await self.runner(["ssh", "-G", *self._ssh_base(user, port), "--", target], timeout=15)
        if result.returncode != 0:
            code, message = _ssh_failure(result)
            raise _refuse(message, code)
        values = {}
        for line in result.stdout.splitlines():
            key, _, value = line.partition(" ")
            values.setdefault(key.lower(), value)
        host = validate_target(values.get("hostname") or target)
        try:
            number = int(values.get("port") or port or 22)
        except ValueError:
            number = 22
        proxied = any(values.get(key, "none") != "none" for key in ("proxycommand", "proxyjump"))
        alias = values.get("hostkeyalias")
        files = (values.get("userknownhostsfile", "") + " " + values.get("globalknownhostsfile", "")).split()
        return {"host": host, "port": number, "proxied": proxied, "files": files,
                "lookup": alias or (host if number == 22 else f"[{host}]:{number}")}

    async def _known_keys(self, resolved):
        known, revoked = [], set()
        for name in resolved["files"]:
            path = os.path.expanduser(name)
            if path == os.devnull or not os.path.isfile(path):
                continue
            result = await self.runner(["ssh-keygen", "-F", resolved["lookup"], "-f", path], timeout=15)
            if result.returncode not in (0, 1):
                raise _refuse("The saved host keys could not be checked, so nothing was sent. Check that "
                              "ssh-keygen works and the known_hosts files are readable.", "host_key_unavailable")
            for line in result.stdout.splitlines():
                parts = line.split()
                if not parts or parts[0].startswith("#"):
                    continue
                marker = parts.pop(0) if parts[0].startswith("@") else None
                if len(parts) < 3:
                    continue
                if marker == "@revoked":
                    revoked.add(parts[2])
                elif marker is None and parts[1] in HOST_KEY_TYPES:
                    known.append((parts[1], parts[2]))
        return known, revoked

    async def host_key(self, target, user=None, port=None):
        """Trusted, unknown or mismatch, with the one key a later connection is pinned to."""
        resolved = await self._resolve(target, user, port)
        known, revoked = await self._known_keys(resolved)
        scanned = []
        if not resolved["proxied"]:
            result = await self.runner(["ssh-keyscan", "-T", "10", "-p", str(resolved["port"]), "-t",
                                        "ed25519,ecdsa,rsa", "--", resolved["host"]], timeout=40)
            for line in result.stdout.splitlines():
                parts = line.split()
                if len(parts) >= 3 and not parts[0].startswith("#") and parts[1] in HOST_KEY_TYPES:
                    scanned.append((parts[1], parts[2]))

        def preferred(keys):
            usable = []
            for kind, blob in keys:
                try:
                    usable.append((HOST_KEY_TYPES.index(kind), kind, blob, fingerprint(blob)))
                except ValueError:
                    continue
            return min(usable)[1:] if usable else (None, None, None)

        if scanned:
            known_types = {kind for kind, _ in known}
            matches = [key for key in scanned if key in known]
            conflict = any(blob in revoked for _, blob in scanned) or any(
                kind in known_types and (kind, blob) not in known for kind, blob in scanned)
            status = "mismatch" if conflict or (known and not matches) else "trusted" if matches else "unknown"
            kind, blob, digest = preferred(matches if status == "trusted" else scanned)
        else:
            known = [key for key in known if key[1] not in revoked]
            status = "trusted" if known else "unknown"
            kind, blob, digest = preferred(known)
        if status == "trusted" and blob is None:
            status = "unknown"
        return {**resolved, "status": status, "type": kind, "blob": blob, "sha256": digest}

    async def _ssh(self, destination, key, script, *, input=None, timeout=60):
        """One fixed script, over a connection that accepts only the given host key."""
        target, user, port = destination
        with tempfile.TemporaryDirectory(prefix="amplifier-remote-") as folder:
            pinned = Path(folder) / "known_hosts"
            pinned.write_text(f"{HOST_KEY_ALIAS} {key[0]} {key[1]}\n", encoding="ascii")
            options = [
                "BatchMode=yes", "NumberOfPasswordPrompts=0", "ForwardAgent=no", "ClearAllForwardings=yes",
                "ConnectTimeout=10", "StrictHostKeyChecking=yes", "ForwardX11=no", "PermitLocalCommand=no",
                "RemoteCommand=none", "ControlMaster=no", "ControlPath=none", "UpdateHostKeys=no",
                "VerifyHostKeyDNS=no", "CheckHostIP=no", "ServerAliveInterval=15", "ServerAliveCountMax=8",
                "IgnoreUnknown=KnownHostsCommand", "KnownHostsCommand=none",
                'UserKnownHostsFile="%s"' % str(pinned).replace("%", "%%"),
                f"GlobalKnownHostsFile={os.devnull}", f"HostKeyAlias={HOST_KEY_ALIAS}",
            ]
            argv = ["ssh", "-T", *[part for option in options for part in ("-o", option)],
                    *self._ssh_base(user, port), "--", target, "/bin/sh -c " + shlex.quote(script)]
            return await self.runner(argv, input=input, timeout=timeout)

    # Probe

    async def probe(self, args):
        destination = _destination(args)
        expected = args.get("knownHostKeySha256")
        key = await self.host_key(*destination)
        report = {"target": destination[0], "user": destination[1], "port": destination[2],
                  "resolvedHost": key["host"], "resolvedPort": key["port"], "hostKeyStatus": key["status"],
                  "hostKeySha256": key["sha256"], "hostKeyType": key["type"], "probed": False,
                  "recommendedMode": None, "notes": []}
        if expected and key["sha256"] and expected != key["sha256"]:
            report.update(hostKeyStatus="mismatch")
        if report["hostKeyStatus"] == "mismatch":
            report["notes"].append("The host key differs from the expected key. Nothing was sent. Find out why "
                                   "it changed before you connect.")
            return report
        if key["status"] == "unknown" and not (expected or args.get("acceptNewHostKey")):
            report["notes"].append(
                "This host key is not yet known. Compare the fingerprint on that computer, then repeat with "
                "knownHostKeySha256 or acceptNewHostKey." if key["sha256"] else
                "The host key could not be read. Check that the computer is reachable, or connect once with ssh.")
            return report
        if not key["blob"]:
            report["notes"].append("The host key could not be read. Nothing was sent.")
            return report
        result = await self._ssh(destination, (key["type"], key["blob"]), PROBE_SCRIPT)
        fields = _fields(result.stdout)
        if result.returncode != 0 or "done" not in fields:
            code, message = _ssh_failure(result)
            if code == "host_key_mismatch":
                report["hostKeyStatus"] = "mismatch"
            if code == "windows":
                report.update(platform={"os": "Windows", "arch": None, "supported": False,
                                        "reason": _unsupported("Windows")}, errorCode="unsupported_platform")
            else:
                report["errorCode"] = code
            report["notes"].append(message)
            return report
        report.update(probed=True, _key=(key["type"], key["blob"]))
        await self._describe(report, fields)
        return report

    async def _describe(self, report, fields):
        def first(name, default=""):
            return fields.get(name, [default])[0]

        os_name, machine = first("os"), first("arch")
        arch = ARCHITECTURES.get(machine)
        supported = os_name == "Linux" and arch is not None
        report["platform"] = {"os": sanitize(os_name, 40), "arch": arch or sanitize(machine, 40),
                              "supported": supported,
                              **({} if supported else {"reason": _unsupported(os_name)})}
        account = sanitize(first("user"), 64)
        report.update(account=account, home=sanitize(first("home"), 500),
                      systemdUser=first("systemd") == "yes",
                      linger={"Linger=yes": True, "Linger=no": False}.get(first("linger")))
        unit_launcher = data_dir = None
        if first("exec"):
            try:
                command = shlex.split(first("exec"))
            except ValueError:
                command = []
            if command:
                unit_launcher = _launcher(command[0])
                if "--data-dir" in command[:-1]:
                    data_dir = command[command.index("--data-dir") + 1]
        consumer = next(filter(None, map(_launcher, fields.get("consumer_launcher", []))), None)
        script = next(filter(None, map(_launcher, fields.get("script_launcher", []))), None)
        signals = [name for name, present in (("installation_folder", "root" in fields), ("service", "unit" in fields),
                   ("data_folder", "data_home" in fields), ("command", script)) if present]
        report["existingInstall"] = bool(signals)
        launcher = unit_launcher or consumer or script
        if signals:
            version = first("version") if _version(first("version")) else None
            report["installation"] = {
                "root": sanitize(first("root"), 500) or None, "launcher": launcher,
                "version": version, "phase": sanitize(first("phase"), 40) or None,
                "serviceState": sanitize(first("service"), 40) or None, "signals": signals}
        # A consumer launcher binds its own data folder; other launchers need the service's.
        report["_dataDir"] = None if launcher == consumer else data_dir
        config = {}
        if first("config"):
            import yaml
            try:
                config = yaml.safe_load(base64.b64decode(first("config"), validate=True).decode())
            except (ValueError, yaml.YAMLError, RecursionError):
                config = {}
        config = config if isinstance(config, dict) else {}
        origins = []
        advertised = config.get("public_origins")
        for value in advertised if isinstance(advertised, list) else []:
            try:
                origins.append(self._origin(value))
            except AppError:
                continue
        try:
            dns = json.loads(first("tailscale", "{}"))["Self"]["DNSName"].rstrip(".").lower()
            dns = dns if _HOST.fullmatch(dns) else None
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            dns = None
        port = config.get("port") if type(config.get("port")) is int else REMOTE_PORT
        suggested = origins[0] if origins else None
        if not suggested:
            host = dns or report["resolvedHost"]
            try:
                suggested = self._origin(validate_origin(f"https://{f'[{host}]' if ':' in host else host}:{port}"))
            except (AppError, ValueError):
                suggested = None
        reachable = None
        if suggested and signals:
            parts = urlsplit(suggested)
            reachable = await self.reachable(parts.hostname, parts.port or 443)
        report["linking"] = {"linkedInstancesEnabled": config.get("linked_instances") is True,
                             "httpsOrigins": origins, "tailscaleDnsName": dns, "suggestedOrigin": suggested,
                             "reachable": reachable}
        if not supported:
            return
        if signals:
            if launcher:
                report["recommendedMode"] = "link_only"
            report["notes"].append("Amplifier is already there. It will not be overwritten or restarted."
                                   if launcher else
                                   "Amplifier files are there but no working command was found. Repair it on that "
                                   "computer; it will not be overwritten.")
            return
        report["recommendedMode"] = "install_and_link"
        if not report["systemdUser"]:
            report["notes"].append("systemd user services are not available to this account, so Amplifier could "
                                   "not stay running there.")
        if report["linger"] is not True:
            report["notes"].append("Setup will try to keep services running after sign-out. If that is refused, "
                                   f"run there: sudo loginctl enable-linger {shlex.quote(account)}")

    @staticmethod
    def _origin(value):
        """An HTTPS address another computer can use: never loopback or setup's unadvertised name."""
        try:
            normalized = validate_origin(value)
            host = urlsplit(normalized).hostname or ""
            if (normalized != value or not normalized.startswith("https://") or is_loopback(host)
                    or re.fullmatch(r"amplifier-[a-f0-9]{32}\.local", host) or host in {"0.0.0.0", "::"}):
                raise ValueError
        except (ValueError, TypeError):
            raise _refuse("Use an exact https:// address that this computer can reach, such as "
                          "https://computer.example.ts.net:8941.", "invalid_origin", 400) from None
        return normalized

    # Plan

    async def plan(self, args):
        destination = _destination(args)
        links = self._outgoing()
        if links is None:
            raise _refuse("Turn on linked instances on this computer first (linked_instances, an HTTPS "
                          "address and local TLS), then restart Amplifier.", "local_links_off")
        probe = await self.probe({**args, "acceptNewHostKey": args.get("trustNewHostKey") is True})
        fp = probe["hostKeySha256"]
        if probe["hostKeyStatus"] == "mismatch":
            raise _refuse(f"The host key ({fp}) differs from the expected key. No plan was made.",
                          "host_key_mismatch")
        if probe["hostKeyStatus"] == "unknown":
            if not fp:
                raise _refuse("The host key could not be read. Check that the computer is reachable.",
                              "host_key_unavailable")
            if args.get("trustNewHostKey") is not True:
                raise _refuse(f"This computer's host key is not yet known: {fp}. Confirm it on that computer, "
                              "then plan again with trustNewHostKey.", "host_key_unconfirmed")
        if not probe["probed"]:
            raise _refuse(probe["notes"][-1], probe.get("errorCode") or "probe_failed")
        if not probe["platform"]["supported"]:
            raise _refuse(probe["platform"]["reason"], "unsupported_platform")
        mode = args.get("mode") or probe["recommendedMode"]
        if mode == "install_and_link" and probe["existingInstall"]:
            raise _refuse("Amplifier is already on that computer. It can only be linked, not installed over.",
                          "existing_installation")
        if mode == "link_only" and not probe["existingInstall"]:
            raise _refuse("There is no Amplifier to link on that computer. Plan an install.", "nothing_to_link")
        installation = probe.get("installation") or {}
        if mode is None or (mode == "link_only" and not installation.get("launcher")):
            raise _refuse(probe["notes"][-1] if probe["notes"] else "That computer cannot be linked.",
                          "no_launcher")
        linking = probe["linking"]
        origin = self._origin(args.get("publicOrigin") or linking["suggestedOrigin"])
        if any(row["origin"] == origin for row in links):
            raise _refuse("This computer is already linked to that address.", "already_linked")
        recipe = None
        if mode == "install_and_link":
            if not probe["systemdUser"]:
                raise _refuse("systemd user services are not available to that account.", "no_systemd")
            if (urlsplit(origin).port or 443) != REMOTE_PORT:
                raise _refuse(f"A new installation serves port {REMOTE_PORT}. Use that port in the address.",
                              "invalid_origin")
            channel = args.get("channel") or "stable"
            channel = CHANNEL_ALIASES.get(channel, channel)
            try:
                selected = await asyncio.to_thread(self.recipe, channel, "linux-" + probe["platform"]["arch"])
                recipe = {"channel": channel, "version": selected["recipe"]["version"],
                          "url": selected["artifact"]["url"], "sha256": selected["artifact"]["sha256"]}
                if not re.fullmatch("[a-f0-9]{64}", recipe["sha256"]) or not _version(recipe["version"]):
                    raise ValueError
            except (OSError, ValueError, KeyError, TypeError, RuntimeError):
                raise _refuse("The release channel could not be read. No plan was made.",
                              "channel_unavailable") from None
            if _version(recipe["version"]) < MIN_REMOTE_VERSION:
                minimum = ".".join(map(str, MIN_REMOTE_VERSION))
                raise _refuse(f"The {channel} channel offers {recipe['version']}, which cannot be linked over "
                              f"SSH yet (needs {minimum}). Choose another channel or try later.",
                              "channel_too_old")
        else:
            if not linking["linkedInstancesEnabled"] or origin not in linking["httpsOrigins"]:
                raise _refuse("Amplifier on that computer is not ready for links. On it, turn on "
                              f"linked_instances, add {origin} to public_origins, and restart Amplifier. "
                              "Its settings are not changed from here.", "remote_links_off")
            version = _version(installation.get("version"))
            if version and version < MIN_REMOTE_VERSION:
                raise _refuse("Update Amplifier on that computer first; its version cannot create a link code.",
                              "remote_too_old")
        binding = {"target": destination[0], "user": destination[1], "port": destination[2], "mode": mode,
                   "hostKeySha256": fp, "publicOrigin": origin,
                   "recipeVersion": recipe["version"] if recipe else None,
                   "recipeSha256": recipe["sha256"] if recipe else None}
        new_key = probe["hostKeyStatus"] == "unknown"
        private = {"key": probe["_key"], "newHostKey": new_key, "account": probe["account"],
                   "home": probe["home"], "arch": probe["platform"]["arch"],
                   "channel": recipe["channel"] if recipe else None,
                   "launcher": installation.get("launcher"), "dataDir": probe["_dataDir"]}
        if recipe:
            private["bootstrapSha256"] = hashlib.sha256(self.bootstrap()).hexdigest()
        token = secrets.token_urlsafe(32)
        expires = int(self.clock()) + PLAN_TTL
        with self._lock:
            now = self.clock()
            self.plans = {k: v for k, v in self.plans.items() if v["expiresAt"] > now}
            while len(self.plans) >= MAX_PLANS:
                del self.plans[next(iter(self.plans))]
            self.plans[hashlib.sha256(token.encode()).hexdigest()] = {
                "binding": binding, "private": private, "expiresAt": expires, "operationId": None, "used": False}
        who = f"{destination[1]}@{destination[0]}" if destination[1] else destination[0]
        if mode == "install_and_link":
            summary = f"Install Amplifier {recipe['version']} on {who} and link it at {origin}."
            steps = ["Check again that nothing is installed there",
                     "Keep Amplifier running after sign-out (systemd linger)",
                     "Copy the checksum-verified setup file and run it without prompts",
                     "Turn on linked instances there, add the address and restart it",
                     "Create a single-use link code there and join it from this computer"]
        else:
            summary = f"Link the Amplifier already on {who} at {origin}. Nothing is installed or restarted."
            steps = ["Create a single-use link code there", "Join it from this computer"]
        apply = {"confirmationToken": token, **{k: v for k, v in binding.items() if v is not None}}
        return {"summary": summary, "steps": steps, "mode": mode, "target": destination[0],
                "user": destination[1], "port": destination[2], "publicOrigin": origin, "recipe": recipe,
                "security": {"hostKeySha256": fp, "hostKeyStatus": probe["hostKeyStatus"], "newHostKey": new_key,
                             "recipeSha256": binding["recipeSha256"],
                             "bootstrapSha256": private.get("bootstrapSha256"),
                             "rollbackEligible": mode == "install_and_link"},
                "scope": SCOPE_NOTE, "confirmationToken": token, "expiresAt": expires, "apply": apply}

    # Apply

    def claim(self, args):
        """Consume a plan token exactly once; any presentation uses it up."""
        digest = hashlib.sha256(str(args.get("confirmationToken") or "").encode()).hexdigest()
        with self._lock:
            plan = self.plans.get(digest)
            if plan is None:
                raise _refuse("That plan is unknown or expired. Make a new plan.", "token_invalid")
            if plan["used"]:
                used = f" It started operation {plan['operationId']}." if plan["operationId"] else ""
                raise _refuse("That plan was already used." + used, "token_used")
            binding = plan["binding"]
            if any(item["phase"] in {"queued", "running"} and item["_host"] == binding["hostKeySha256"]
                   for item in self.operations.values()):
                raise _refuse("Another operation for that computer is waiting or running.", "busy")
            plan["used"] = True
            if self.clock() >= plan["expiresAt"]:
                raise _refuse("That plan expired. Make a new plan.", "token_expired")
            if any(args.get(key) != value for key, value in binding.items()):
                raise _refuse("These arguments differ from the reviewed plan. Make a new plan.", "plan_mismatch")
            now = self.clock()
            operation = {"operationId": uuid.uuid4().hex, "phase": "queued", "step": "queued", "message": "",
                         "target": binding["target"], "mode": binding["mode"], "linkedInstanceId": None,
                         "rollbackResult": None, "startedAt": now, "updatedAt": now,
                         "_host": binding["hostKeySha256"]}
            plan["operationId"] = operation["operationId"]
            self.operations[operation["operationId"]] = operation
            for identity in list(self.operations):
                if len(self.operations) <= MAX_OPERATIONS:
                    break
                if self.operations[identity]["phase"] not in {"queued", "running"}:
                    del self.operations[identity]
                    self.tasks.pop(identity, None)
        return operation, plan

    def start(self, operation, plan):
        self.tasks[operation["operationId"]] = self.spawn(self._run(operation, plan))

    async def wait(self, operation_id):
        task = self.tasks.get(operation_id)
        if task:
            await asyncio.shield(task)
        return self.public(self.operations[operation_id])

    def update(self, operation, **changes):
        if "message" in changes:
            changes["message"] = sanitize(changes["message"])
        if changes.get("rollbackResult"):
            changes["rollbackResult"] = sanitize(changes["rollbackResult"])
        operation.update(changes, updatedAt=self.clock())

    @staticmethod
    def public(operation):
        return {key: value for key, value in operation.items() if not key.startswith("_")}

    def status(self, args):
        identity = args.get("operationId")
        if identity is not None:
            if identity not in self.operations:
                raise _refuse("No such operation. Operations are not kept after a restart.", "not_found", 404)
            return self.public(self.operations[identity])
        limit = args.get("limit") or 10
        rows = list(self.operations.values())[::-1][:min(limit, MAX_OPERATIONS)]
        return {"operations": [self.public(row) for row in rows]}

    async def _run(self, operation, plan):
        try:
            self.update(operation, phase="running", step="preflight", message="Checking the other computer.")
            binding, private = plan["binding"], plan["private"]
            destination = (binding["target"], binding["user"], binding["port"])
            if binding["mode"] == "install_and_link":
                launcher = await self._install(operation, binding, private, destination)
                if launcher is None:
                    return
                if not await self._configure(operation, binding, private, destination, launcher):
                    return
                data_dir = None
            else:
                launcher, data_dir = private["launcher"], private["dataDir"]
            await self._link(operation, binding, private, destination, launcher, data_dir)
        except asyncio.CancelledError:
            self.update(operation, phase="failed", message="Interrupted. Probe the computer to see what was done.")
            raise
        except AppError as error:
            self._fail(operation, str(error))
        except Exception:
            self.update(operation, phase="failed",
                        message="An unexpected error stopped the operation. Probe the computer before retrying.")

    def _fail(self, operation, message, **changes):
        self.update(operation, phase="failed", message=message, **changes)

    async def _install(self, operation, binding, private, destination):
        report = await self.probe({"target": destination[0], "user": destination[1], "port": destination[2],
                                   "knownHostKeySha256": binding["hostKeySha256"]})
        if not report["probed"]:
            return self._fail(operation, report["notes"][-1])
        if (not report["platform"]["supported"] or report["platform"]["arch"] != private["arch"]
                or not report["systemdUser"]):
            return self._fail(operation, "That computer changed since the plan. Nothing was installed.")
        if report["existingInstall"]:
            return self._fail(operation, "Amplifier is now on that computer. It was not touched; plan a link.")
        self.update(operation, step="linger", message="Keeping services running after sign-out.")
        result = await self._ssh(destination, private["key"], LINGER_SCRIPT)
        if _fields(result.stdout).get("linger") != ["yes"]:
            return self._fail(operation, "Nothing was installed. Run this on that computer, then plan again: "
                              f"sudo loginctl enable-linger {shlex.quote(private['account'])}")
        payload = self.bootstrap()
        if hashlib.sha256(payload).hexdigest() != private["bootstrapSha256"]:
            return self._fail(operation, "The setup file changed since the plan. Make a new plan.")
        self.update(operation, step="installing",
                    message="Installing. The download can take several minutes.")
        script = install_script(sha256=private["bootstrapSha256"], channel=private["channel"],
                                recipe_sha256=binding["recipeSha256"])
        result = await self._ssh(destination, private["key"], script, input=payload, timeout=INSTALL_TIMEOUT)
        fields = _fields(result.stdout)
        if "error" in fields:
            reasons = {"checksum": "The copied setup file did not match its checksum.",
                       "download": "Python could not be downloaded there.",
                       "python_checksum": "The downloaded Python did not match its checksum.",
                       "curl": "Install curl on that computer first."}
            return self._fail(operation, reasons.get(fields["error"][0], "Setup could not be prepared there.")
                              + " Nothing was installed.")
        outcome = _json_line(result.stdout, "schemaVersion") or {}
        launcher = _launcher(outcome.get("launcher"))
        if outcome.get("status") in {"ready", "installed"} and launcher:
            return launcher
        if result.returncode != 0 or (not outcome and "exit" not in fields):
            # Setup may still be running there; its own rollback decides, not this side.
            return self._fail(operation, "The connection ended before setup reported a result. Probe the "
                              "computer before doing anything else.", rollbackResult="unknown")
        self._rolled_back(operation, private, outcome)
        return None

    def _rolled_back(self, operation, private, outcome):
        reason = sanitize(outcome.get("message") or "Setup did not finish.", 300)
        rollback = outcome.get("rollback") if isinstance(outcome.get("rollback"), dict) else {}
        status, detail = rollback.get("status"), sanitize(rollback.get("message"), 300)
        if status == "rolled-back":
            return self.update(operation, phase="rolled_back", step="rollback", message=reason,
                               rollbackResult=detail or "The unfinished installation was removed.")
        if status == "not-needed":
            return self._fail(operation, reason, rollbackResult="not needed: nothing was installed")
        root = f"{private['home'].rstrip('/')}/.local/share/amplifier"
        self._fail(operation, reason, step="rollback",
                   rollbackResult=f"{status or 'not reported'}: {detail or 'No removal was confirmed.'} "
                                  f"Check {root} on that computer.")

    async def _configure(self, operation, binding, private, destination, launcher):
        """Only for the installation this operation just created."""
        self.update(operation, step="configure", message="Turning on linked instances there.")
        program = shlex.quote(launcher)
        kept = "Amplifier was installed and kept, but linking is not set up. "
        result = await self._ssh(destination, private["key"], _PREFIX + f"{program} config get public_origins\n")
        import yaml
        try:
            origins = yaml.safe_load(result.stdout)
        except (yaml.YAMLError, RecursionError):
            origins = None
        if result.returncode != 0 or not isinstance(origins, list) or not all(isinstance(o, str) for o in origins):
            self._fail(operation, kept + "Its settings could not be read.")
            return False
        value = shlex.quote(json.dumps(list(dict.fromkeys([*origins, binding["publicOrigin"]]))))
        result = await self._ssh(
            destination, private["key"], _PREFIX +
            f"{program} config set public_origins {value} linked_instances true >/dev/null && "
            f"{program} service restart >/dev/null && p configured yes\n", timeout=300)
        if _fields(result.stdout).get("configured") != ["yes"]:
            self._fail(operation, kept + "It did not restart with the new settings.")
            return False
        return True

    async def _link(self, operation, binding, private, destination, launcher, data_dir):
        self.update(operation, step="offer", message="Creating a single-use link code there.")
        # A join that cannot connect would leave a pending reservation in the local ledger.
        origin = urlsplit(binding["publicOrigin"])
        if not await self.reachable(origin.hostname, origin.port or 443):
            kept = ("Amplifier was installed and kept, but linking is not set up. "
                    if binding["mode"] == "install_and_link" else "")
            return self._fail(operation, f"{kept}This computer cannot reach {binding['publicOrigin']}, so no link "
                              "code was created. Check the network and firewall, then make a new plan.")
        command = [launcher, *(("--data-dir", data_dir) if data_dir else ()), "linked-instances", "offer",
                   "--origin", binding["publicOrigin"], "--json"]
        result = await self._ssh(destination, private["key"], _PREFIX + shlex.join(command) + "\n")
        offer = _json_line(result.stdout, "ok")
        if not offer or offer.get("ok") is not True or not isinstance(offer.get("code"), str):
            detail = (offer or {}).get("message") or _ssh_failure(result)[1]
            return self._fail(operation, f"No link code was created. {detail}")
        self.update(operation, step="join", message="Joining from this computer.")
        join = {"commandId": "remote-install-" + operation["operationId"], "code": offer["code"]}
        try:
            try:
                row = await self.links.join(join)
            except AppError as error:
                if error.code != "link_join_unconfirmed":
                    raise
                row = await self.links.join(join)  # The same command and code reconcile safely.
        except AppError as error:
            if error.code == "link_join_unconfirmed":
                return self._fail(operation, "Joining was not confirmed. Check Linked instances on both "
                                  "computers before trying again.")
            return self._fail(operation, f"The computers were not linked. {error}")
        note = ""
        try:
            await self.links.status({"instanceId": row["instanceId"]})
        except AppError:
            note = " It did not answer a status check yet."
        self.update(operation, phase="ready", step="done", linkedInstanceId=row["instanceId"],
                    message=f"Linked.{note} {SCOPE_NOTE}")

    # Human approval for agent calls

    def request_approval(self, operation, plan, session_id):
        binding = plan["binding"]
        identity = APPROVAL_PREFIX + operation["operationId"]
        request_hash = hashlib.sha256(json.dumps([identity, session_id, binding], sort_keys=True).encode()).hexdigest()
        install = binding["mode"] == "install_and_link"
        who = f"{binding['user']}@{binding['target']}" if binding["user"] else binding["target"]
        lines = [f"Install Amplifier {binding['recipeVersion']} on {who} over SSH and link it."
                 if install else f"Link the Amplifier already on {who}. Nothing is installed or restarted.",
                 f"Address: {binding['publicOrigin']}",
                 f"Host key{' (NEW, not yet known - check it on that computer)' if plan['private']['newHostKey'] else ''}: "
                 f"{binding['hostKeySha256']}"]
        if install:
            lines.append("If setup fails, only the unfinished new installation is removed.")
        self.approvals[identity] = {"sessionId": session_id, "operation": operation, "plan": plan,
                                    "requestHash": request_hash}
        self.update(operation, step="awaiting_approval", message="Waiting for the person to approve.")
        return {"id": identity, "kind": "remote-install", "requiresHuman": True, "tool": "remoteInstall",
                "title": f"{'Install Amplifier and link' if install else 'Link'} {who}",
                "prompt": "\n".join(lines), "options": ["allow", "deny"], "status": "pending",
                "requestHash": request_hash, "createdAt": self.clock(), "expiresAt": plan["expiresAt"]}

    def request_hash(self, approval_id):
        pending = self.approvals.get(approval_id)
        return pending["requestHash"] if pending else ""

    def drop_session(self, session_id):
        for identity, pending in list(self.approvals.items()):
            if pending["sessionId"] == session_id:
                del self.approvals[identity]
                self._fail(pending["operation"], "The chat was deleted before approval. Nothing was changed.")


def _settle_card(service, session_id, card_id, status):
    session = service._session(session_id)
    for card in session.get("approvals", []):
        if card["id"] == card_id and card["status"] == "pending":
            card["status"] = status
            service._publish_changes(sessions={session_id})


async def _expire(service, identity, delay):
    await asyncio.sleep(delay)
    async with service.lock:
        pending = service.remote_install.approvals.pop(identity, None)
        if pending:
            service.remote_install._fail(pending["operation"], "Approval was not given in time. Nothing was changed.")
            _settle_card(service, pending["sessionId"], identity, "expired")


async def dispatch(service, action, args, origin, caller_session_id, *, admission_check=None):
    installer = service.remote_install
    if action == "remoteInstall.discover":
        return {"accepted": True, "result": await installer.discover()}
    if action == "remoteInstall.probe":
        report = await installer.probe(args)
        return {"accepted": True, "result": {k: v for k, v in report.items() if not k.startswith("_")}}
    if action == "remoteInstall.plan":
        return {"accepted": True, "result": await installer.plan(args)}
    if action == "remoteInstall.status":
        return {"accepted": True, "result": installer.status(args)}
    if action != "remoteInstall.apply":
        raise AppError("Unknown action: " + action, 404)
    if admission_check is not None:
        admission_check()
    human = origin == "ui"
    if not human and not caller_session_id:
        raise AppError("A person must approve a remote install. Call this from a chat.", 403)
    if human:
        operation, plan = installer.claim(args)
        installer.start(operation, plan)
        return {"accepted": True, "result": installer.public(operation)}
    async with service.lock:
        session = service._session(caller_session_id)
        operation, plan = installer.claim(args)
        card = installer.request_approval(operation, plan, session["id"])
        session.setdefault("approvals", []).append(card)
        service._publish_changes(sessions={session["id"]})
    service._task(_expire(service, card["id"], max(0, plan["expiresAt"] - installer.clock())))
    return {"accepted": True, "approvalId": card["id"], "result": installer.public(operation)}


async def decide(service, args, origin, *, admission_check=None, include_state=True):
    """``approval.respond`` for a remote install. Only the signed-in owner; Full access never answers it."""
    if admission_check is not None:
        admission_check()
    if origin != "ui":
        raise AppError("This tool requested user approval. It must be answered by the user.", 403)
    installer = service.remote_install
    identity = args["id"]
    async with service.lock:
        session = service._session(args.get("sessionId") or service.state.get("selectedSessionId"))
        card = next((row for row in session.get("approvals", []) if row["id"] == identity), None)
        if card is None:
            raise AppError("Approval not found.", 404)
        if card["status"] != "pending":
            raise AppError("This permission request is no longer pending.", 409)
        pending = installer.approvals.get(identity)
        if pending is None or pending["sessionId"] != session["id"] or installer.clock() >= card["expiresAt"]:
            installer.approvals.pop(identity, None)
            if pending:
                installer._fail(pending["operation"], "Approval was not given in time. Nothing was changed.")
            _settle_card(service, session["id"], identity, "expired")
            raise AppError("This install request expired. Make a new plan; nothing was changed.", 409)
        if args.get("expectedRequestHash") not in (None, pending["requestHash"]):
            raise AppError("The request changed. Review it before deciding.", 409)
        if "optionId" in args or args.get("expectedApprovalScope"):
            raise AppError("Allow or deny this request.", 409)
        allowed = args["decision"] in {"allow", "approve"}
        del installer.approvals[identity]
        _settle_card(service, session["id"], identity, "allow" if allowed else "deny")
        operation = pending["operation"]
        if allowed:
            installer.start(operation, pending["plan"])
        else:
            installer._fail(operation, "Declined. Nothing was changed.")
        return {"accepted": True, "result": installer.public(operation),
                **({"state": service.browser_state()} if include_state else {})}
