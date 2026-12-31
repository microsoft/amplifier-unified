"""Remote Linux install and link over SSH (#2393 Phase 1B).

The fake SSH transport runs the product's real remote scripts under /bin/sh in a
fake remote home, with the real ``linked-instances offer`` CLI and a real
link ledger on each side. Only SSH itself and the host tools are stand-ins.
"""
import asyncio
import base64
import builtins
from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import zipfile

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

from amplifier_web import consumer_online, deployment, remote_install, tls
from amplifier_web.errors import AppError
from amplifier_web.linked_instances import LinkedInstances, failure
from amplifier_web.remote_install import Completed, RemoteInstaller
from amplifier_web.service import AppService
from test_consumer_online import bootstrap_inputs  # noqa: F401

pytestmark = pytest.mark.skipif(os.name == "nt", reason="Runs the POSIX remote scripts")
REPO = Path(__file__).resolve().parents[1]
ORIGIN = "https://box.tailnet.ts.net:8941"
RECIPE_SHA = "ab" * 32


def host_key():
    public = ed25519.Ed25519PrivateKey.generate().public_key()
    return public.public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).split()[1].decode()


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + text)
    path.chmod(0o755)
    return path


class Remote:
    """One fake computer behind the SSH seam."""

    def __init__(self, root, *, os_name="Linux", arch="x86_64", linger="yes", may_linger=True, systemd=True):
        self.home, self.bin = root / "remote-home", root / "remote-bin"
        self.home.mkdir(parents=True)
        self.data = self.home / ".local/share/amplifier/app"
        self.key = host_key()
        self.known = root / "known_hosts"
        self.calls, self.scripts, self.pinned = [], [], []
        self.tailscale = Completed(127, "", "tailscale was not found")
        self.stderr = None
        self.corrupt_input = self.drop_after_install = False
        linger_file = root / "linger"
        linger_file.write_text(linger)
        executable(self.bin / "uname", f'case "$1" in -s) echo {os_name};; -m) echo {arch};; esac\n')
        executable(self.bin / "id", 'case "$1" in -un) echo dev;; *) exec /usr/bin/id "$@";; esac\n')
        executable(self.bin / "loginctl",
                   f'case "$*" in *enable-linger*) {"echo yes > " + shlex.quote(str(linger_file)) if may_linger else "exit 1"};;\n'
                   f'*) echo "Linger=$(cat {shlex.quote(str(linger_file))})";; esac\n')
        executable(self.bin / "systemctl",
                   f'case "$*" in *show-environment*) exit {0 if systemd else 1};; *is-active*) echo active;; esac\n')
        executable(self.bin / "tailscale", "echo '{\"Self\": {\"DNSName\": \"box.tailnet.ts.net.\"}}'\n")
        executable(self.bin / "python3.13", f'exec {shlex.quote(sys.executable)} "$@"\n')

    def install(self, *, kind="consumer", origins=(ORIGIN,), linked=True, version="0.145.39"):
        """Amplifier as it might already exist there; its launcher runs the real CLI."""
        root = self.home / ".local/share/amplifier"
        data = self.data if kind == "consumer" else self.home / ".amplifier-unified"
        data.mkdir(parents=True, exist_ok=True)
        tls.setup_local_ca(data, {"bind": ["127.0.0.1"], "port": 8941, "public_origins": list(origins),
                                  "linked_instances": linked})
        launcher = root / "bin/amplifier" if kind == "consumer" else self.home / ".local/bin/amplifier-unified"
        executable(launcher,
                   f'echo "$*" >> {shlex.quote(str(self.home / "launcher.log"))}\n'
                   'case "$*" in "service restart") exit 0;; esac\n'
                   f'export PYTHONPATH={shlex.quote(str(REPO))}\n'
                   f'[ "$1" = --data-dir ] || set -- --data-dir {shlex.quote(str(data))} "$@"\n'
                   f'exec {shlex.quote(sys.executable)} -m amplifier_web.cli "$@"\n')
        if kind == "consumer":
            (root / "consumer-installation.json").write_text(json.dumps({"version": version, "phase": "complete"}))
            python = root / "bootstrap/python/bin/python3.13"
            python.parent.mkdir(parents=True, exist_ok=True)
            if not python.exists():
                executable(python, f'exec {shlex.quote(sys.executable)} "$@"\n')
        else:
            unit = self.home / ".config/systemd/user/amplifier-unified.service"
            unit.parent.mkdir(parents=True)
            unit.write_text(f"[Service]\nExecStart={launcher} --no-open --data-dir {data} --workspace {self.home} serve\n")
        self.installed_data = data
        return launcher

    def log(self):
        path = self.home / "launcher.log"
        return path.read_text().splitlines() if path.exists() else []

    async def __call__(self, argv, *, input=None, timeout=30):
        self.calls.append(argv)
        if argv[0] == "tailscale":
            return self.tailscale
        if argv[0] == "ssh-keygen":
            return await remote_install.run_process(argv, timeout=timeout)
        if argv[0] == "ssh-keyscan":
            return Completed(0, f"# comment\n{argv[-1]} ssh-ed25519 {self.key}\n", "")
        if argv[1] == "-G":
            return Completed(0, f"hostname {argv[-1]}\nport 22\nuserknownhostsfile {self.known}\n"
                             "globalknownhostsfile /dev/null\n", "")
        options = {value.split("=", 1)[0]: value.split("=", 1)[1] for value in argv if "=" in value}
        pinned = Path(options["UserKnownHostsFile"].strip('"')).read_text()
        self.pinned.append(pinned)
        if self.stderr:
            return Completed(255, "", self.stderr)
        if pinned.split()[-1] != self.key:
            return Completed(255, "", "Host key verification failed.")
        command = shlex.split(argv[-1])
        assert command[:2] == ["/bin/sh", "-c"] and len(command) == 3 and argv[-3] == "--"
        self.scripts.append(command[2])
        installing = "bootstrap.pyz" in command[2]
        if installing and self.corrupt_input:
            input = input + b"x"
        process = await asyncio.create_subprocess_exec(
            "/bin/sh", "-c", command[2], stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, cwd=self.home,
            env={"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin"})
        out, err = await process.communicate(input or b"")
        if installing and self.drop_after_install:
            return Completed(255, "", "Connection closed by remote host")
        return Completed(process.returncode, out.decode(), err.decode())


class Transport:
    """Peer requests reach the remote installation's real ledger."""

    def __init__(self, remote):
        self.remote = remote

    def issuer(self):
        data = self.remote.installed_data
        return LinkedInstances(data, deployment.load_server_config(data, create=False))

    async def enroll(self, route, payload):
        return self.issuer().enroll(payload, route.origin)

    async def status(self, route, payload, credential):
        return self.issuer().peer_status(payload, "Bearer ali_" + credential)


def local_config(enabled=True):
    return {**deployment.DEFAULT_SERVER, "public_origins": ["https://here.tailnet.ts.net:8941"],
            "linked_instances": enabled, "tls": {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"}}


def recipe(version="0.145.39", sha=RECIPE_SHA):
    def resolve(channel, target):
        resolve.calls.append((channel, target))
        return {"recipe": {"version": version}, "artifact": {"url": "https://github.com/recipe.json", "sha256": sha}}
    resolve.calls = []
    return resolve


def payload(remote, outcome, *, exit_code=0):
    """A stand-in setup zipapp: records its arguments and reports the given outcome."""
    source = ("import json, pathlib, sys\n"
              "home = pathlib.Path.home()\n"
              "(home / 'bootstrap-args').write_text(' '.join(sys.argv[1:]))\n"
              f"print(json.dumps({outcome!r}))\n"
              f"raise SystemExit({exit_code})\n")
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr("__main__.py", source)
    return output.getvalue()


def ready(remote):
    return {"schemaVersion": 1, "ok": True, "status": "ready",
            "launcher": str(remote.home / ".local/share/amplifier/bin/amplifier")}


class Clock:
    now = 1_000_000.0

    def __call__(self):
        return self.now


def installer(tmp_path, remote, *, links=None, **options):
    options.setdefault("recipe", recipe())
    links = links or LinkedInstances(tmp_path / "local", local_config(), transport=Transport(remote))

    async def reachable(host, port):
        return True

    return RemoteInstaller(links, runner=remote, ssh_config=tmp_path / "ssh-config", reachable=reachable, **options)


TRUST = {"target": "box", "trustNewHostKey": True}


async def applied(engine, plan):
    operation, saved = engine.claim(plan["apply"])
    engine.start(operation, saved)
    return await engine.wait(operation["operationId"])


@contextmanager
def refused(code):
    with pytest.raises(AppError) as info:
        yield
    assert info.value.code == "remote_install_" + code, str(info.value)


# Discovery

TAILSCALE = {"Self": {"HostName": "here", "DNSName": "here.tailnet.ts.net."}, "Peer": {
    "a": {"HostName": "Box", "DNSName": "box.tailnet.ts.net.", "OS": "linux", "Online": True,
          "TailscaleIPs": ["100.64.0.1"]},
    "b": {"HostName": "laptop", "DNSName": "laptop.tailnet.ts.net.", "OS": "macOS", "Online": False},
    "c": {"HostName": "-oProxyCommand=x", "DNSName": ""},
}}

SSH_CONFIG = """# personal
Include ~/.ssh/extra
Host *
  IdentityFile ~/.ssh/id_ed25519
Host box-alias
  HostName 100.64.0.1
  IdentityFile ~/.ssh/id_rsa
Host nas build-* !nope ?x
  HostName=192.168.1.20
Match host nas
  HostName should-not-apply
Host "quoted name" -oProxyCommand=evil
Host broken "unterminated
"""


async def test_discovery_merges_sources_marks_links_and_reads_no_keys(tmp_path, monkeypatch):
    remote = Remote(tmp_path / "r")
    remote.install()
    engine = installer(tmp_path, remote)
    await engine.links.join({"commandId": "join-1", "code": Transport(remote).issuer().offer(
        {"commandId": "offer-1", "origin": ORIGIN})["code"]})
    config = tmp_path / "ssh-config"
    config.write_text(SSH_CONFIG)
    (tmp_path / "id_ed25519").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
    remote.tailscale = Completed(0, json.dumps(TAILSCALE), "")
    opened, original = [], io.open
    monkeypatch.setattr(io, "open", lambda file, *a, **k: opened.append(str(file)) or original(file, *a, **k))
    monkeypatch.setattr(builtins, "open", io.open)

    found = await engine.discover()

    assert not [name for name in opened if "id_" in Path(name).name]
    assert remote.calls == [["tailscale", "status", "--json"]]
    assert found["tailscaleAvailable"] and found["sshConfigRead"] and found["sshConfigIncludesSkipped"]
    rows = {row["host"]: row for row in found["candidates"]}
    assert set(rows) == {"box-alias", "laptop.tailnet.ts.net", "nas"}
    assert rows["box-alias"] == {
        "host": "box-alias", "source": "both", "displayName": "Box", "sshAlias": "box-alias",
        "tailscaleDnsName": "box.tailnet.ts.net", "os": "linux", "online": True, "alreadyLinked": True,
        "linkedInstanceId": engine.links.list()["links"][0]["instanceId"], "label": "box.tailnet.ts.net"}
    assert rows["laptop.tailnet.ts.net"]["source"] == "tailscale" and rows["laptop.tailnet.ts.net"]["online"] is False
    assert rows["nas"] == {"host": "nas", "source": "ssh_config", "displayName": "nas", "sshAlias": "nas",
                           "alreadyLinked": False}


@pytest.mark.parametrize("status", [Completed(127, "", "tailscale was not found"), Completed(1, "", "stopped"),
                                    Completed(0, "not json", ""), Completed(0, "[]", "")],
                         ids=["absent", "stopped", "garbage", "shape"])
async def test_discovery_works_without_tailscale_or_config(tmp_path, status):
    remote = Remote(tmp_path / "r")
    remote.tailscale = status
    engine = installer(tmp_path, remote, links=LinkedInstances(tmp_path / "off", local_config(False)))
    assert await engine.discover() == {
        "candidates": [], "truncated": False, "tailscaleAvailable": False, "sshConfigRead": False,
        "sshConfigIncludesSkipped": False, "linkedInstancesAvailable": False}


@pytest.mark.parametrize("content", [b"\xff\xfe\x00bad", b"-----BEGIN OPENSSH PRIVATE KEY-----\nHost x\n",
                                     b"Host " + b"x" * (300 * 1024)], ids=["binary", "key", "huge"])
def test_a_malformed_or_key_like_ssh_config_is_ignored(tmp_path, content):
    (tmp_path / "config").write_bytes(content)
    assert remote_install.read_ssh_hosts(tmp_path / "config") == ({}, False, False)


def test_a_config_link_to_a_key_is_never_read(tmp_path, monkeypatch):
    (tmp_path / "id_rsa").write_text("Host leaked\n")
    (tmp_path / "config").symlink_to(tmp_path / "id_rsa")
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("A key file was read"))
    assert remote_install.read_ssh_hosts(tmp_path / "config") == ({}, False, False)


# Target validation

@pytest.mark.parametrize("args", [
    {"target": "-oProxyCommand=touch pwned"}, {"target": "; rm -rf /"}, {"target": "box; id"},
    {"target": "a b"}, {"target": "box\n"}, {"target": "$(id)"}, {"target": "`id`"}, {"target": "user@box"},
    {"target": "a|b"}, {"target": ""}, {"target": "x" * 254}, {"target": "fe80::1%-oX"},
    {"target": "box", "user": "-l"}, {"target": "box", "user": "a b"}, {"target": "box", "user": "a@b"},
    {"target": "box", "port": 0}, {"target": "box", "port": 65536}, {"target": "box", "port": True},
    {"target": "box", "port": "22"},
], ids=str)
async def test_injection_is_refused_before_any_process(tmp_path, args):
    remote = Remote(tmp_path / "r")
    engine = installer(tmp_path, remote)
    for call in (engine.probe, engine.plan):
        with refused("invalid_target"):
            await call(dict(args))
    assert remote.calls == []


async def test_a_config_hostname_cannot_smuggle_an_option(tmp_path):
    remote = Remote(tmp_path / "r")
    engine = installer(tmp_path, remote)

    async def resolve(argv, **options):
        return Completed(0, "hostname -oProxyCommand=evil\nport 22\n", "")

    engine.runner = resolve
    with refused("invalid_target"):
        await engine.probe({"target": "box"})


@pytest.mark.parametrize("target", ["box", "box.tailnet.ts.net", "192.168.1.20", "fd7a:115c::1", "my_host-2"])
def test_ordinary_targets_are_accepted(target):
    assert remote_install.validate_target(target) == target


# Probe

@pytest.mark.parametrize("arch", ["x86_64", "aarch64"])
async def test_probe_of_a_fresh_linux_computer(tmp_path, arch):
    remote = Remote(tmp_path / "r", arch=arch, linger="no")
    report = await installer(tmp_path, remote).probe({"target": "box", "acceptNewHostKey": True})
    assert report["hostKeyStatus"] == "unknown" and report["hostKeySha256"].startswith("SHA256:")
    assert report["platform"] == {"os": "Linux", "arch": arch, "supported": True}
    assert report["systemdUser"] is True and report["linger"] is False
    assert report["existingInstall"] is False and report["recommendedMode"] == "install_and_link"
    assert report["linking"]["suggestedOrigin"] == ORIGIN
    assert any("sudo loginctl enable-linger dev" in note for note in report["notes"])
    assert not list(remote.home.iterdir())  # Probing changes nothing there.
    argv = next(call for call in remote.calls if call[0] == "ssh" and call[1] != "-G")
    for option in ("BatchMode=yes", "NumberOfPasswordPrompts=0", "ForwardAgent=no", "ClearAllForwardings=yes",
                   "ConnectTimeout=10", "StrictHostKeyChecking=yes"):
        assert argv[argv.index(option) - 1] == "-o"
    assert not [value for value in argv if "StrictHostKeyChecking=no" in value]
    assert argv[-3:-1] == ["--", "box"] and remote.pinned == [f"amplifier-remote-install ssh-ed25519 {remote.key}\n"]


@pytest.mark.parametrize("kind", ["consumer", "script"])
async def test_probe_of_an_existing_installation_recommends_only_linking(tmp_path, kind):
    remote = Remote(tmp_path / "r")
    launcher = remote.install(kind=kind)
    report = await installer(tmp_path, remote).probe({"target": "box", "acceptNewHostKey": True})
    assert report["existingInstall"] is True and report["recommendedMode"] == "link_only"
    assert report["installation"]["launcher"] == str(launcher)
    assert report["linking"]["linkedInstancesEnabled"] is True and report["linking"]["httpsOrigins"] == [ORIGIN]
    assert report["linking"]["reachable"] is True
    assert report["_dataDir"] == (None if kind == "consumer" else str(remote.installed_data))
    assert "PRIVATE" not in json.dumps(report)


async def test_leftover_files_without_a_command_are_never_installed_over(tmp_path):
    remote = Remote(tmp_path / "r")
    (remote.home / ".local/share/amplifier").mkdir(parents=True)
    (remote.home / ".local/share/amplifier/notes.txt").write_text("mine")
    engine = installer(tmp_path, remote)
    report = await engine.probe({"target": "box", "acceptNewHostKey": True})
    assert report["existingInstall"] is True and report["recommendedMode"] is None
    with refused("no_launcher"):
        await engine.plan(TRUST)


@pytest.mark.parametrize("os_name, words", [("Darwin", "Phase 2"), ("MINGW64_NT", "Only Linux")])
async def test_other_platforms_are_reported_honestly(tmp_path, os_name, words):
    remote = Remote(tmp_path / "r", os_name=os_name)
    engine = installer(tmp_path, remote)
    report = await engine.probe({"target": "box", "acceptNewHostKey": True})
    assert report["platform"]["supported"] is False and words in report["platform"]["reason"]
    assert report["recommendedMode"] is None
    with refused("unsupported_platform"):
        await engine.plan(TRUST)


async def test_windows_shells_are_deferred_to_signed_installers(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.stderr = "'/bin/sh' is not recognized as an internal or external command"
    report = await installer(tmp_path, remote).probe({"target": "box", "acceptNewHostKey": True})
    assert report["errorCode"] == "unsupported_platform" and "#1917" in report["platform"]["reason"]


async def test_probe_errors_are_classified_without_remote_text(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.stderr = "Permission denied (publickey). amp-link-v1.secret"
    report = await installer(tmp_path, remote).probe({"target": "box", "acceptNewHostKey": True})
    assert report["errorCode"] == "auth_failed" and "amp-link" not in json.dumps(report)


async def test_an_unknown_host_key_is_shown_but_not_connected_to(tmp_path):
    remote = Remote(tmp_path / "r")
    engine = installer(tmp_path, remote)
    report = await engine.probe({"target": "box"})
    assert report["hostKeyStatus"] == "unknown" and report["probed"] is False
    assert report["hostKeySha256"] == remote_install.fingerprint(remote.key) and remote.pinned == []
    assert (await engine.probe({"target": "box", "knownHostKeySha256": report["hostKeySha256"]}))["probed"]
    with refused("host_key_unconfirmed"):
        await engine.plan({"target": "box"})


async def test_a_trusted_host_key_needs_no_acknowledgement(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.known.write_text(f"box ssh-ed25519 {remote.key}\n")
    engine = installer(tmp_path, remote)
    report = await engine.probe({"target": "box"})
    assert report["hostKeyStatus"] == "trusted" and report["probed"]
    assert (await engine.plan({"target": "box"}))["security"]["newHostKey"] is False
    assert remote.known.read_text() == f"box ssh-ed25519 {remote.key}\n"  # Never written.


@pytest.mark.parametrize("case", ["changed", "revoked", "expected"])
async def test_a_host_key_mismatch_is_always_refused(tmp_path, case):
    remote = Remote(tmp_path / "r")
    args = {"target": "box", "acceptNewHostKey": True}
    if case == "changed":
        remote.known.write_text(f"box ssh-ed25519 {host_key()}\n")
    elif case == "revoked":
        remote.known.write_text(f"@revoked box ssh-ed25519 {remote.key}\n")
    else:
        args["knownHostKeySha256"] = remote_install.fingerprint(host_key())
    engine = installer(tmp_path, remote)
    report = await engine.probe(args)
    assert report["hostKeyStatus"] == "mismatch" and not report["probed"] and remote.pinned == []
    with refused("host_key_mismatch"):
        await engine.plan({**TRUST, **{k: v for k, v in args.items() if k == "knownHostKeySha256"}})


@pytest.mark.skipif(not shutil.which("ssh"), reason="Needs the OpenSSH client")
async def test_the_real_ssh_accepts_every_hardened_option(tmp_path):
    seen = []

    async def capture(argv, **options):
        real = await remote_install.run_process(["ssh", "-F", "/dev/null", "-G", *argv[1:]])
        seen.append(real)
        return Completed(0, "", "")

    engine = RemoteInstaller(None, runner=capture)
    await engine._ssh(("example.invalid", "dev", 2222), ("ssh-ed25519", host_key()), "echo 'x'")
    assert seen[0].returncode == 0, seen[0].stderr
    resolved = dict(line.split(" ", 1) for line in seen[0].stdout.splitlines() if " " in line)
    assert resolved["batchmode"] == "yes" and resolved["forwardagent"] == "no"
    assert resolved["stricthostkeychecking"] in {"true", "yes"} and resolved["port"] == "2222"
    assert resolved["globalknownhostsfile"] == os.devnull


async def test_the_real_runner_reports_absent_and_slow_tools():
    assert (await remote_install.run_process(["amplifier-no-such-tool"])).returncode == 127
    assert (await remote_install.run_process(["sleep", "5"], timeout=0.1)).returncode == 124
    assert (await remote_install.run_process(["cat"], input=b"hello")).stdout == "hello"


@pytest.mark.parametrize("address, allowed", [
    ("https://nas.local:8941", True), ("https://192.168.1.20:8941", True), (ORIGIN, True),
    ("https://amplifier-" + "a" * 32 + ".local:8941", False), ("https://127.0.0.1:8941", False),
    ("https://localhost:8941", False), ("https://0.0.0.0:8941", False), ("https://box:8941/path", False),
])
def test_only_addresses_another_computer_can_use(address, allowed):
    if allowed:
        assert RemoteInstaller._origin(address) == address
    else:
        with refused("invalid_origin"):
            RemoteInstaller._origin(address)


# Plan and token

async def test_plan_pins_the_recipe_and_host_key(tmp_path):
    remote = Remote(tmp_path / "r")
    resolve = recipe()
    clock = Clock()
    engine = installer(tmp_path, remote, recipe=resolve, clock=clock)
    plan = await engine.plan(TRUST)
    assert resolve.calls == [("recommended", "linux-x86_64")]
    assert plan["mode"] == "install_and_link" and plan["publicOrigin"] == ORIGIN
    assert plan["security"] == {
        "hostKeySha256": remote_install.fingerprint(remote.key), "hostKeyStatus": "unknown", "newHostKey": True,
        "recipeSha256": RECIPE_SHA, "bootstrapSha256": hashlib.sha256(engine.bootstrap()).hexdigest(),
        "rollbackEligible": True}
    assert plan["apply"] == {
        "confirmationToken": plan["confirmationToken"], "target": "box", "mode": "install_and_link",
        "hostKeySha256": plan["security"]["hostKeySha256"], "publicOrigin": ORIGIN,
        "recipeVersion": "0.145.39", "recipeSha256": RECIPE_SHA}
    assert plan["expiresAt"] == int(clock.now) + 600 and "Install & Link" in plan["scope"]
    assert not list(remote.home.iterdir())


async def test_plan_never_installs_over_an_existing_installation(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.install()
    engine = installer(tmp_path, remote)
    with refused("existing_installation"):
        await engine.plan({**TRUST, "mode": "install_and_link"})
    plan = await engine.plan(TRUST)
    assert plan["mode"] == "link_only" and plan["recipe"] is None and not plan["security"]["rollbackEligible"]


async def test_plan_refuses_what_could_not_work(tmp_path):
    remote = Remote(tmp_path / "r")
    for options, args, code in (
            ({"recipe": recipe("0.145.36")}, TRUST, "channel_too_old"),
            ({"recipe": recipe(sha="bad")}, TRUST, "channel_unavailable"),
            ({}, {**TRUST, "mode": "link_only"}, "nothing_to_link"),
            ({}, {**TRUST, "publicOrigin": "https://localhost:8941"}, "invalid_origin"),
            ({}, {**TRUST, "publicOrigin": "http://box:8941"}, "invalid_origin"),
            ({}, {**TRUST, "publicOrigin": "https://box.tailnet.ts.net:9000"}, "invalid_origin"),
            ({"links": LinkedInstances(tmp_path / "off", local_config(False))}, TRUST, "local_links_off")):
        with refused(code):
            await installer(tmp_path, remote, **options).plan(args)


async def test_an_existing_installation_without_links_is_not_reconfigured(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.install(linked=False)
    before = (remote.data / "config/server.yaml").read_bytes()
    with refused("remote_links_off"):
        await installer(tmp_path, remote).plan(TRUST)
    assert (remote.data / "config/server.yaml").read_bytes() == before and remote.log() == []


async def test_tokens_are_single_use_bound_and_expire(tmp_path):
    remote = Remote(tmp_path / "r")
    clock = Clock()
    engine = installer(tmp_path, remote, clock=clock)
    with refused("token_invalid"):
        engine.claim({"confirmationToken": "made-up"})

    plan = await engine.plan(TRUST)
    engine.claim(plan["apply"])
    with refused("token_used"):
        engine.claim(plan["apply"])

    other = installer(tmp_path, remote, clock=clock)
    for key, value in (("target", "other"), ("mode", "link_only"), ("publicOrigin", "https://evil.example:8941"),
                       ("hostKeySha256", "SHA256:" + "A" * 43), ("recipeSha256", "cd" * 32), ("user", "root"),
                       ("port", 2222)):
        plan = await other.plan(TRUST)
        with refused("plan_mismatch"):
            other.claim({**plan["apply"], key: value})
        with refused("token_used"):
            other.claim(plan["apply"])

    plan = await other.plan(TRUST)
    clock.now += 601
    with refused("token_expired"):
        other.claim(plan["apply"])


async def test_a_busy_computer_does_not_consume_the_next_token(tmp_path):
    remote = Remote(tmp_path / "r")
    engine = installer(tmp_path, remote)
    first, second = await engine.plan(TRUST), await engine.plan(TRUST)
    operation, _ = engine.claim(first["apply"])
    with refused("busy"):
        engine.claim(second["apply"])
    operation["phase"] = "failed"
    engine.claim(second["apply"])


# Apply

async def test_install_and_link(tmp_path, caplog):
    remote = Remote(tmp_path / "r", linger="no")
    engine = installer(tmp_path, remote)
    # What the packaged setup would create; the stand-in setup only reports it.
    outcome = ready(remote)
    data_origin = "https://localhost:8941"

    def build():
        return payload(remote, outcome)

    engine.bootstrap = build
    plan = await engine.plan(TRUST)
    real = remote.__call__

    async def install_then_run(argv, **options):
        result = await real(argv, **options)
        if "bootstrap.pyz" in argv[-1]:
            remote.install(origins=[data_origin], linked=False)
        return result

    engine.runner = install_then_run
    result = await applied(engine, plan)

    assert result["phase"] == "ready" and result["step"] == "done", result
    assert "Install & Link" in result["message"] and result["rollbackResult"] is None
    assert (remote.home / "bootstrap-args").read_text() == (
        f"--channel recommended --recipe-sha256 {RECIPE_SHA} --fresh-only --rollback-failed-install "
        "--yes --no-open --json")
    links = engine.links.list()["links"]
    assert [link["instanceId"] for link in links] == [result["linkedInstanceId"]]
    assert links[0]["origin"] == ORIGIN
    config = deployment.load_server_config(remote.data, create=False)
    assert config["linked_instances"] is True and config["public_origins"] == [data_origin, ORIGIN]
    log = remote.log()
    assert log[0] == "config get public_origins" and log[1].startswith("config set public_origins ")
    assert log[2] == "service restart" and log[3] == f"linked-instances offer --origin {ORIGIN} --json"
    for text in (json.dumps(result), json.dumps(engine.status({})), caplog.text, str(remote.calls)):
        assert "amp-link" not in text and "PRIVATE KEY" not in text
    with refused("token_used"):
        engine.claim(plan["apply"])


@pytest.mark.parametrize("kind", ["consumer", "script"])
async def test_link_only_never_runs_an_installer(tmp_path, kind):
    remote = Remote(tmp_path / "r")
    remote.install(kind=kind)
    engine = installer(tmp_path, remote)
    engine.bootstrap = lambda: pytest.fail("Linking must not build a setup file")
    result = await applied(engine, await engine.plan(TRUST))
    assert result["phase"] == "ready" and result["linkedInstanceId"], result
    assert not [script for script in remote.scripts if "bootstrap.pyz" in script or "config set" in script]
    offer = f"linked-instances offer --origin {ORIGIN} --json"
    assert remote.log() == ([offer] if kind == "consumer" else [f"--data-dir {remote.installed_data} {offer}"])
    assert "amp-link" not in json.dumps(engine.status({}))
    with refused("already_linked"):
        await engine.plan(TRUST)


async def test_an_unreachable_address_leaves_no_pending_link(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.install()

    class Unreachable(Transport):
        async def enroll(self, route, payload):
            raise failure("link_unavailable")

    engine = installer(tmp_path, remote,
                       links=LinkedInstances(tmp_path / "local", local_config(), transport=Unreachable(remote)))
    plan = await engine.plan(TRUST)
    checked = []

    async def unreachable(host, port):
        checked.append((host, port))
        return False

    engine.reachable = unreachable
    result = await applied(engine, plan)

    assert result["phase"] == "failed" and "cannot reach" in result["message"], result
    assert checked == [("box.tailnet.ts.net", 8941)] and remote.log() == []  # No link code was requested.
    ledger = json.loads(engine.links.store.path.read_text())
    assert not [row for row in ledger["commands"].values() if "pending" in row] and ledger["links"] == {}


async def test_the_real_runner_bounds_what_it_keeps(monkeypatch):
    monkeypatch.setattr(remote_install, "MAX_OUTPUT", 1000)
    result = await remote_install.run_process(["sh", "-c", "cat; echo end; head -c 300000 /dev/zero >&2"],
                                              input=b"x" * 500_000)
    assert result.returncode == 0 and len(result.stdout) == len(result.stderr) == 1000
    assert result.stdout.endswith("xend\n")
    assert (await remote_install.run_process(["yes"], timeout=0.2)).returncode == 124


@pytest.mark.parametrize("returncode", [127, 124, 255])
async def test_an_unchecked_host_key_file_is_a_refusal(tmp_path, returncode):
    remote = Remote(tmp_path / "r")
    remote.known.write_text(f"@revoked box ssh-ed25519 {remote.key}\n")
    engine = installer(tmp_path, remote)

    async def run(argv, **options):
        return Completed(returncode, "", "failed") if argv[0] == "ssh-keygen" else await remote(argv, **options)

    engine.runner = run
    for args in ({"target": "box", "acceptNewHostKey": True}, {"target": "box"}):
        with refused("host_key_unavailable"):
            await engine.probe(args)
    assert remote.pinned == [] and not [call for call in remote.calls if call[0] == "ssh-keyscan"]


async def test_a_proxied_connection_never_pins_a_revoked_key(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.known.write_text(f"box ssh-ed25519 {remote.key}\n@revoked box ssh-ed25519 {remote.key}\n")
    engine = installer(tmp_path, remote)

    async def run(argv, **options):
        result = await remote(argv, **options)
        if argv[:2] == ["ssh", "-G"]:
            return result._replace(stdout=result.stdout + "proxycommand relay %h\n")
        return result

    engine.runner = run
    report = await engine.probe({"target": "box", "acceptNewHostKey": True})
    assert report["hostKeyStatus"] == "unknown" and not report["probed"] and remote.pinned == []


@pytest.mark.parametrize("advertised", ["5", "true", "https://box:8941", "{a: 1}", "[7, null]"])
async def test_hostile_probe_output_is_bounded(tmp_path, advertised):
    engine = installer(tmp_path, Remote(tmp_path / "r"))
    report = {"resolvedHost": "box", "notes": []}
    config = base64.b64encode(f"public_origins: {advertised}\n".encode()).decode()
    await engine._describe(report, {"os": ["Linux"], "arch": ["x86_64"], "systemd": ["yes"],
                                    "user": ["u\x1b" + "u" * 5000], "home": ["/h\x1b" + "h" * 5000],
                                    "config": [config]})
    assert len(report["account"]) == 64 and len(report["home"]) == 500
    assert report["account"].isprintable() and report["home"].isprintable()
    assert report["linking"]["httpsOrigins"] == []


async def planned_install(tmp_path, remote, outcome, exit_code=0):
    engine = installer(tmp_path, remote)
    engine.bootstrap = lambda: payload(remote, outcome, exit_code=exit_code)
    return engine, await engine.plan(TRUST)


async def test_a_checksum_mismatch_runs_nothing(tmp_path):
    remote = Remote(tmp_path / "r")
    engine, plan = await planned_install(tmp_path, remote, ready(remote))
    remote.corrupt_input = True
    result = await applied(engine, plan)
    assert result["phase"] == "failed" and "checksum" in result["message"]
    assert not (remote.home / "bootstrap-args").exists() and engine.links.list()["links"] == []


@pytest.mark.parametrize("rollback, phase, words", [
    ({"status": "rolled-back", "message": "The unfinished installation was removed."}, "rolled_back", "removed"),
    ({"status": "kept", "message": "This installation finished setup."}, "failed", "kept: This installation"),
    ({"status": "not-needed"}, "failed", "not needed"),
    (None, "failed", "not reported"),
])
async def test_a_failed_fresh_install_reports_the_exact_rollback(tmp_path, rollback, phase, words):
    remote = Remote(tmp_path / "r")
    outcome = {"schemaVersion": 1, "ok": False, "status": "unknown",
               "message": "The service did not start. Authorization: Bearer abc123",
               **({"rollback": rollback} if rollback else {})}
    engine, plan = await planned_install(tmp_path, remote, outcome, exit_code=1)
    result = await applied(engine, plan)
    assert result["phase"] == phase and words in result["rollbackResult"], result
    assert result["message"].startswith("The service did not start.") and "abc123" not in json.dumps(result)
    assert engine.links.list()["links"] == []


async def test_a_dropped_connection_claims_no_outcome(tmp_path):
    remote = Remote(tmp_path / "r")
    engine, plan = await planned_install(tmp_path, remote, {"schemaVersion": 1, "ok": False, "status": "failed"})
    remote.drop_after_install = True
    result = await applied(engine, plan)
    assert result["phase"] == "failed" and result["rollbackResult"] == "unknown"


async def test_refused_linger_installs_nothing(tmp_path):
    remote = Remote(tmp_path / "r", linger="no", may_linger=False)
    engine, plan = await planned_install(tmp_path, remote, ready(remote))
    result = await applied(engine, plan)
    assert result["phase"] == "failed" and result["message"].endswith("sudo loginctl enable-linger dev")
    assert not (remote.home / "bootstrap-args").exists()


@pytest.mark.parametrize("change", ["installed", "key"])
async def test_a_computer_which_changed_after_planning_is_left_alone(tmp_path, change):
    remote = Remote(tmp_path / "r")
    engine, plan = await planned_install(tmp_path, remote, ready(remote))
    if change == "installed":
        remote.install()
    else:
        remote.key = host_key()
    result = await applied(engine, plan)
    assert result["phase"] == "failed" and not (remote.home / "bootstrap-args").exists(), result
    assert remote.log() == []


async def test_status_is_bounded_and_redacted(tmp_path):
    remote = Remote(tmp_path / "r")
    clock = Clock()
    engine = installer(tmp_path, remote, clock=clock)
    identities = []
    for _ in range(remote_install.MAX_OPERATIONS + 5):
        operation, _ = engine.claim((await engine.plan(TRUST))["apply"])
        engine.update(operation, phase="failed", message="x " * 2000)
        identities.append(operation["operationId"])
    assert len(engine.operations) == remote_install.MAX_OPERATIONS
    rows = engine.status({})["operations"]
    assert [row["operationId"] for row in rows] == identities[::-1][:10]
    assert len(engine.status({"limit": 20})["operations"]) == 20 and len(rows[0]["message"]) <= 600
    assert not [key for key in rows[0] if key.startswith("_")]
    assert engine.status({"operationId": identities[-1]})["operationId"] == identities[-1]
    with refused("not_found"):
        engine.status({"operationId": identities[0]})
    assert len(engine.plans) <= remote_install.MAX_PLANS


@pytest.mark.parametrize("secret", [
    "amp-link-v1.eyJzZWNyZXQiOiJ4In0", "Authorization: Basic dXNlcjpwYXNz", "bearer ali_abcdef",
    "Cookie: session=abc", "ali_" + "s" * 43,
    "-----BEGIN OPENSSH PRIVATE KEY-----\nc2VjcmV0\n-----END OPENSSH PRIVATE KEY-----",
    "-----BEGIN RSA PRIVATE KEY-----\ntruncated",
])
def test_secrets_are_redacted(secret):
    cleaned = remote_install.sanitize("before " + secret)
    assert cleaned.startswith("before [redacted]"), cleaned
    for part in ("eyJz", "dXNl", "abcdef", "session=abc", "sssss", "c2Vj", "truncated"):
        assert part not in cleaned


# The setup file we send

def test_the_setup_file_matches_the_packaged_bootstrap(tmp_path):
    from scripts.package_consumer_bootstrap import MODULES, bootstrap
    assert set(remote_install.BOOTSTRAP_MODULES) == set(MODULES)
    data = remote_install.build_bootstrap()
    assert data == remote_install.build_bootstrap()
    (tmp_path / "bootstrap.pyz").write_bytes(data)
    assert bootstrap(tmp_path / "bootstrap.pyz", hashlib.sha256(data).hexdigest())["pythonMinimum"] == "3.13"
    usage = subprocess.run([sys.executable, "-I", "-B", str(tmp_path / "bootstrap.pyz"), "--help"],
                           capture_output=True, text=True, timeout=60, check=True).stdout
    assert all(flag in usage for flag in ("--recipe-sha256", "--fresh-only", "--rollback-failed-install"))


def test_the_fallback_python_matches_the_locked_runtime():
    lock = json.loads((REPO / "packaging/consumer/python/lock.json").read_text())
    rows = {row["target"]: (row["url"], row["sha256"]) for row in lock["assets"]}
    assert remote_install.PYTHON == {arch: rows[f"{arch}-unknown-linux-gnu"] for arch in ("x86_64", "aarch64")}


@pytest.mark.parametrize("outcome, kind, fresh_only, rolls_back", [
    ("unknown", "fresh", True, True), ("failed", "fresh", True, True), ("ready", "fresh", True, False),
    ("installed", "fresh", True, False), ("failed", "consumer", True, False), ("failed", "consumer", False, False),
])
def test_setup_rolls_back_only_an_unfinished_fresh_install(
        bootstrap_inputs, monkeypatch, tmp_path, capsys, outcome, kind, fresh_only, rolls_back):
    from test_consumer_online import offered
    operation = {"id": "a" * 32, "root": str(tmp_path / "installed")}
    requests, actions = [], []

    def backend(python, request, path):
        actions.append(request["action"])
        if request["action"] != "install":
            return offered(request, kind=kind)
        (tmp_path / "installed").mkdir()
        return {"schemaVersion": 1, "ok": outcome in {"ready", "installed"}, "status": outcome, "operation": operation}

    def run(command, **options):
        assert command[1:5] == ["-B", "-I", "-m", "amplifier_web.consumer_setup"] and options["timeout"]
        requests.append(json.loads(Path(command[-1]).read_text()))
        return subprocess.CompletedProcess(command, 0, json.dumps({"status": "rolled-back", "message": "Removed."}))

    monkeypatch.setattr(consumer_online, "_backend", backend)
    monkeypatch.setattr(consumer_online.subprocess, "run", run)
    consumer_online.main([*bootstrap_inputs, "--rollback-failed-install", *(["--fresh-only"] if fresh_only else [])])
    result = json.loads(capsys.readouterr().out)
    assert requests == ([{"schemaVersion": 1, "action": "rollback", "operation": operation}] if rolls_back else [])
    if fresh_only and kind != "fresh":
        assert actions == ["discover"]  # Never an install request over an existing installation.
        assert result["status"] == "failed" and result["rollback"] == {"status": "not-needed"}
    else:
        assert "install" in actions
        assert result.get("rollback") == ({"status": "rolled-back", "message": "Removed."} if rolls_back else None)


@pytest.mark.parametrize("returned, planned", [(False, False), (True, True)],
                         ids=["competing-install", "earlier-operation"])
def test_setup_never_rolls_back_an_operation_it_did_not_create(
        bootstrap_inputs, monkeypatch, tmp_path, capsys, returned, planned):
    from test_consumer_online import offered
    other = {"id": "b" * 32, "root": str(tmp_path / "installed")}
    kept = tmp_path / "installed" / "other-installation"

    def backend(python, request, path):
        if request["action"] != "install":
            found = offered(request)
            return {**found, "operation": other} if planned and request["action"] == "plan" else found
        # Another installation saved its unfinished operation at the destination.
        kept.parent.mkdir()
        kept.write_text("theirs")
        return {"schemaVersion": 1, "ok": False, "status": "failed", "message": "Check it again.",
                **({"operation": other} if returned else {})}

    def run(command, **options):
        # Discovery would hand back the other operation, and rollback would remove it.
        request = json.loads(Path(command[-1]).read_text())
        if request["action"] == "rollback":
            kept.unlink()
        return subprocess.CompletedProcess(command, 0, json.dumps({"status": "rolled-back", "operation": other}))

    monkeypatch.setattr(consumer_online, "_backend", backend)
    monkeypatch.setattr(consumer_online.subprocess, "run", run)
    consumer_online.main([*bootstrap_inputs, "--rollback-failed-install", "--yes"])
    rollback = json.loads(capsys.readouterr().out)["rollback"]
    assert kept.read_text() == "theirs"
    assert rollback["status"] == "kept" and rollback["message"].startswith("Removal was not run")


@pytest.mark.parametrize("appeared", [{"kind": "consumer"}, {"operation": {"id": "b" * 32, "root": "/x"}}],
                         ids=["installed", "unfinished"])
def test_fresh_only_refuses_an_installation_which_appears_after_discovery(
        bootstrap_inputs, monkeypatch, capsys, appeared):
    from test_consumer_online import offered
    actions = []

    def backend(python, request, path):
        actions.append(request["action"])
        found = offered(request)
        return found if request["action"] == "discover" else {**found, **appeared}

    monkeypatch.setattr(consumer_online, "_backend", backend)
    assert consumer_online.main([*bootstrap_inputs, "--fresh-only", "--yes"]) == 1
    assert actions == ["discover", "plan"]
    assert "already on that computer" in json.loads(capsys.readouterr().out)["message"]


def test_setup_refuses_a_release_other_than_the_reviewed_one(bootstrap_inputs, monkeypatch, capsys):
    monkeypatch.setattr(consumer_online, "_backend", lambda *a: pytest.fail("Nothing may run"))
    assert consumer_online.main([*bootstrap_inputs, "--recipe-sha256", RECIPE_SHA]) == 1
    assert "reviewed version" in json.loads(capsys.readouterr().out)["message"]


# The shared action surface

@pytest.fixture
async def app(tmp_path):
    remote = Remote(tmp_path / "r")
    remote.install()
    service = AppService(tmp_path / "data", workspace=tmp_path, server_config=local_config())
    engine = installer(tmp_path, remote, spawn=service._task,
                       links=LinkedInstances(service.data_dir, local_config(), transport=Transport(remote)))
    service.remote_install = engine
    await service.dispatch("session.create", {"workspace": str(tmp_path)})
    try:
        yield service, engine, remote, service.state["selectedSessionId"]
    finally:
        await service.close()


async def agent(app, action, args):
    service, _, _, session = app
    return await service._app_bridge("dispatch", {"action": action, "args": args}, session)


def card(app):
    service, _, _, session = app
    return service._session(session)["approvals"][-1]


def test_the_settings_catalog_lists_the_whole_workflow():
    from amplifier_web import settings_navigation
    entries = {row["id"]: row for row in settings_navigation.settings_catalog()["entries"]}
    for identity in ("linked-instances", "linked-instances.connections-between-amplifiers"):
        assert entries[identity]["readActions"] == [
            "remoteInstall." + name for name in ("discover", "probe", "plan", "status")]
        assert entries[identity]["writeActions"] == ["remoteInstall.apply"]


async def test_actions_are_discoverable_with_exact_schemas(app):
    service, _, _, session = app
    listed = await service._app_bridge("list_actions", {"prefix": "remoteInstall."}, session)
    schemas = {row["name"]: row["inputSchema"] for row in listed["items"]}
    assert set(schemas) == {"remoteInstall." + name for name in ("discover", "probe", "plan", "apply", "status")}
    assert all(schema["additionalProperties"] is False for schema in schemas.values())
    assert schemas["remoteInstall.apply"]["required"] == [
        "confirmationToken", "target", "mode", "hostKeySha256", "publicOrigin"]
    from amplifier_web.service import ACTION_POLICIES
    assert {name.split(".")[1]: ACTION_POLICIES[name]["access"] for name in schemas} == {
        "discover": "peer_read", "probe": "peer_read", "plan": "peer_read", "status": "peer_read",
        "apply": "domain_authoritative"}


@pytest.mark.parametrize("action, args", [
    ("probe", {}), ("probe", {"target": "box", "command": "id"}), ("probe", {"target": "box", "port": 0}),
    ("plan", {"target": "box", "channel": "nightly"}), ("plan", {"target": "box", "mode": "reinstall"}),
    ("apply", {"target": "box"}), ("status", {"limit": 500}), ("discover", {"path": "/etc"}),
])
async def test_schemas_reject_other_input(app, action, args):
    with pytest.raises(AppError):
        await agent(app, "remoteInstall." + action, args)
    assert app[2].calls == []


async def test_an_agent_apply_waits_for_the_persons_approval(app):
    service, engine, remote, session = app
    plan = (await agent(app, "remoteInstall.plan", TRUST))["result"]
    started = await agent(app, "remoteInstall.apply", plan["apply"])
    operation = started["result"]["operationId"]
    assert started["result"]["phase"] == "queued" and started["result"]["step"] == "awaiting_approval"
    pending = card(app)
    assert pending["id"] == started["approvalId"] and pending["requiresHuman"] is True
    assert plan["security"]["hostKeySha256"] in pending["prompt"] and ORIGIN in pending["prompt"]
    assert plan["confirmationToken"] not in json.dumps(pending)
    assert engine.tasks == {} and remote.log() == []

    with pytest.raises(AppError, match="answered by the user"):
        await agent(app, "approval.respond", {"id": pending["id"], "decision": "allow"})
    service.access_mode.full = lambda *a: True
    await service.access_mode.settle(session)
    assert card(app)["status"] == "pending" and engine.tasks == {}
    with pytest.raises(AppError, match="changed"):
        await service.dispatch("approval.respond", {"sessionId": session, "id": pending["id"],
                                                    "decision": "allow", "expectedRequestHash": "0" * 64})

    await service.dispatch("approval.respond", {"sessionId": session, "id": pending["id"], "decision": "approve"})
    await engine.wait(operation)
    status = (await agent(app, "remoteInstall.status", {"operationId": operation}))["result"]
    assert status["phase"] == "ready" and status["linkedInstanceId"], status
    assert card(app)["status"] == "allow" and "amp-link" not in json.dumps(service.state, default=str)
    with pytest.raises(AppError, match="no longer pending"):
        await service.dispatch("approval.respond", {"sessionId": session, "id": pending["id"], "decision": "allow"})


@pytest.mark.parametrize("ending", ["deny", "expired", "restarted"])
async def test_without_approval_nothing_changes(app, ending):
    service, engine, remote, session = app
    plan = (await agent(app, "remoteInstall.plan", TRUST))["result"]
    operation = (await agent(app, "remoteInstall.apply", plan["apply"]))["result"]["operationId"]
    identity = card(app)["id"]
    answer = {"sessionId": session, "id": identity, "decision": "deny" if ending == "deny" else "allow"}
    if ending == "deny":
        await service.dispatch("approval.respond", answer)
    else:
        if ending == "expired":
            engine.clock = lambda: card(app)["expiresAt"] + 1
        else:
            engine.approvals.clear()  # A new host has no saved plan.
        with pytest.raises(AppError, match="expired"):
            await service.dispatch("approval.respond", answer)
    assert engine.tasks == {} and remote.log() == [] and card(app)["status"] in {"deny", "expired"}
    if ending != "restarted":
        assert engine.status({"operationId": operation})["phase"] == "failed"
    with pytest.raises(AppError, match="already used"):
        await agent(app, "remoteInstall.apply", plan["apply"])


async def test_the_owners_own_apply_starts_without_a_second_question(app):
    service, engine, _, _ = app
    plan = (await service.dispatch("remoteInstall.plan", TRUST))["result"]
    started = await service.dispatch("remoteInstall.apply", plan["apply"])
    assert (await engine.wait(started["result"]["operationId"]))["phase"] == "ready"
    for origin in ("agent", "scheduler", "user"):
        with pytest.raises(AppError, match="person must approve"):
            await service.dispatch("remoteInstall.apply", plan["apply"], origin=origin)
