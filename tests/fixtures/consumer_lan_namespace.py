"""Actual multicast/TLS qualification in a task-owned, empty Linux namespace.

Run only inside an owned DTU, using unshare -n, with the packaged interpreter.
--module/--libraries permit testing a source candidate with acquired dependencies;
the receipt distinguishes those inputs from a final packaged-installation test.
No host interface, daemon, resolver, trust store or firewall is modified.
"""
import argparse
import asyncio
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import time


def ip(*args):
    return subprocess.run(["ip", *args], check=True, capture_output=True, text=True).stdout


async def qualify(args):
    if (sys.platform != "linux" or os.geteuid() != 0
            or os.readlink("/proc/self/ns/net") == os.readlink("/proc/1/ns/net")
            or {row["ifname"] for row in json.loads(ip("-j", "link"))} != {"lo"}):
        raise RuntimeError("Use an empty task-owned network namespace inside its DTU.")
    if args.libraries:
        sys.path.insert(0, str(args.libraries.resolve()))
    if args.module:
        import amplifier_web
        spec = importlib.util.spec_from_file_location("amplifier_web.consumer_discovery", args.module)
        discovery = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = discovery
        spec.loader.exec_module(discovery)
    else:
        from amplifier_web import consumer_discovery as discovery
    from amplifier_web.consumer_network import prepare_consumer_network
    from amplifier_web.deployment import load_server_config
    from amplifier_web.tls import ssl_context
    from zeroconf import IPVersion
    from zeroconf.asyncio import AsyncZeroconf, AsyncServiceInfo

    root = args.output.resolve()
    root.mkdir(parents=True, exist_ok=False)
    started = time.monotonic()
    report = {"status": "FAIL", "syntheticNetwork": True, "externalNetworkDisabled": True,
              "sourceModuleSha256": hashlib.sha256(Path(discovery.__file__).read_bytes()).hexdigest(),
              "installedModule": not bool(args.module), "stages": []}
    owner, client, servers = None, None, []
    try:
        ip("link", "set", "lo", "up")
        for name, address in (("lan0", "192.168.82.2/24"), ("lan1", "10.82.0.2/24")):
            ip("link", "add", name, "type", "dummy")
            ip("link", "set", name, "up", "multicast", "on")
            ip("addr", "add", address, "dev", name)
        ip("-6", "addr", "add", "fd12:3456::2/64", "dev", "lan0", "nodad")
        prepared = prepare_consumer_network(root / "state")
        config = load_server_config(root / "state")
        context = ssl_context(root / "state", config)
        certificate = (root / "state/config/tls/leaf.crt").read_bytes()
        trust = ssl.create_default_context(cafile=prepared["caCertificate"])

        async def connected(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nOK")
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        for address in ("0.0.0.0", "::"):
            servers.append(await asyncio.start_server(connected, address, prepared["port"], ssl=context))
        owner = discovery.ConsumerLanAdvertisement.for_listener(
            root / "state", config, [sock for server in servers for sock in server.sockets])

        async def check(expected):
            nonlocal client
            await owner.refresh()
            assert set(owner.snapshot.addresses) == set(expected), (owner.snapshot, expected)
            if client is not None:
                await client.async_close()
                client = None
            if expected:
                versions = {":" in address for address in expected}
                version = IPVersion.All if len(versions) == 2 else (IPVersion.V6Only if True in versions else IPVersion.V4Only)
                client = AsyncZeroconf(interfaces=list(owner.snapshot.interfaces), ip_version=version)
                info = AsyncServiceInfo(discovery.SERVICE, f"Amplifier-{prepared['installationId']}.{discovery.SERVICE}")
                assert await info.async_request(client.zeroconf, 5000), "Multicast lookup failed"
                assert set(info.parsed_addresses()) == set(expected), info.parsed_addresses()
                assert info.server == prepared["stableName"] + "."
                for address in expected:
                    reader, writer = await asyncio.open_connection(
                        address, prepared["port"], ssl=trust, server_hostname=prepared["stableName"])
                    try:
                        writer.write(b"GET / HTTP/1.1\r\nHost: " + prepared["stableName"].encode() + b"\r\n\r\n")
                        await writer.drain()
                        assert (await reader.read()).endswith(b"\r\n\r\nOK")
                    finally:
                        writer.close()
                        await writer.wait_closed()
            assert (root / "state/config/tls/leaf.crt").read_bytes() == certificate
            report["stages"].append({"addresses": expected, "status": owner.status,
                                     "multicastLookup": bool(expected), "verifiedTLSRoutes": len(expected)})

        await check(["192.168.82.2", "10.82.0.2", "fd12:3456::2"])
        ip("addr", "del", "192.168.82.2/24", "dev", "lan0")
        ip("addr", "add", "192.168.82.3/24", "dev", "lan0")
        await check(["192.168.82.3", "10.82.0.2", "fd12:3456::2"])
        for address, name in (("192.168.82.3/24", "lan0"), ("10.82.0.2/24", "lan1"), ("fd12:3456::2/64", "lan0")):
            ip("addr", "del", address, "dev", name)
        await check([])
        ip("-6", "addr", "add", "fd12:3456::4/64", "dev", "lan0", "nodad")
        await check(["fd12:3456::4"])
        report.update(status="PASS", elapsedSeconds=round(time.monotonic() - started, 3),
                      installationId=prepared["installationId"], certificateUnchanged=True)
    except BaseException as error:
        report["errorType"] = type(error).__name__
        raise
    finally:
        if client is not None:
            await client.async_close()
        if owner is not None:
            await owner.close()
        for server in servers:
            server.close()
            await server.wait_closed()
        report["publisherClosed"] = owner is None or owner.publication is None
        (root / "result.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--module", type=Path)
    parser.add_argument("--libraries", type=Path)
    asyncio.run(qualify(parser.parse_args()))
