#!/usr/bin/env python3
"""Compose online or complete Inno Setup around the shared setup reader."""
from __future__ import annotations

import argparse
import errno
import json
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from package_consumer_bootstrap import MODULES, TARGETS, bootstrap, branding, digest, python_asset

WEBVIEW_OFFLINE_URLS = {
    "windows-x86_64": "https://go.microsoft.com/fwlink/p/?LinkId=2124701",
    "windows-aarch64": "https://go.microsoft.com/fwlink/p/?LinkId=2099616",
}


def define(name, value):
    value = str(value)
    if any(character in value for character in '\r\n"'):
        raise ValueError("Invalid Inno Setup source input")
    return '#define ' + name + ' "' + value + '"\n'


def _desktop(client, client_manifest, prerequisite, prerequisite_manifest, output, target, *, complete=False):
    from package_consumer_desktop import _client_metadata, _validate_client_tree
    sys.path.insert(0, str(ROOT))
    from amplifier_web.consumer_bundles import _regular
    from amplifier_web.windows_consumer_desktop import MANIFEST, inventory, source_info
    client, client_manifest, prerequisite, prerequisite_manifest = map(Path, (client, client_manifest, prerequisite, prerequisite_manifest))
    metadata = _client_metadata(client_manifest, target)
    _validate_client_tree(client, mac=False)
    if metadata['entrypoint'] != 'Amplifier.exe':
        raise ValueError('Use the ordinary Amplifier Windows app entry.')
    runtime = json.loads(prerequisite_manifest.read_bytes())
    product = 'microsoft-edge-webview2-standalone' if complete else 'microsoft-edge-webview2-bootstrapper'
    url = WEBVIEW_OFFLINE_URLS[target] if complete else 'https://go.microsoft.com/fwlink/p/?LinkId=2124703'
    if (not isinstance(runtime, dict) or runtime.get('schema_version') != 1 or runtime.get('product') != product
            or runtime.get('signature') != 'Valid' or not re.search(r'(^|,\s*)O=Microsoft Corporation(,|$)', runtime.get('publisher', ''))
            or runtime.get('url') != url or (complete and runtime.get('target') != target)
            or _regular(prerequisite).st_size != runtime.get('bytes')
            or digest(prerequisite) != runtime.get('sha256')):
        raise ValueError('Use the producer-verified Microsoft WebView2 installer for this setup mode and architecture.')
    destination = output / 'native'
    shutil.copytree(client, destination, symlinks=False)
    files = []
    for path in sorted(destination.rglob('*')):
        if path.is_file():
            files.append({'path': path.relative_to(destination).as_posix(), 'size': path.stat().st_size, 'sha256': digest(path)})
    value = {key: metadata[key] for key in ('schema_version', 'product', 'version', 'source', 'entrypoint')}
    value.update(targets=[target], files=files)
    raw = (json.dumps(value, sort_keys=True) + '\n').encode()
    inventory(raw, target)
    (destination / MANIFEST).write_bytes(raw)
    selected, _, _ = source_info(destination, digest(destination / MANIFEST), target)
    shutil.copyfile(prerequisite, output / 'MicrosoftEdgeWebview2Setup.exe')
    return selected, runtime


def _host(archive, host_archive, host_archive_sha256, host_manifest_sha256, output, target):
    """Verify the exact included ZIP, without executing its interpreter."""
    sys.path.insert(0, str(ROOT))
    from amplifier_web.consumer_bundles import _regular, stage_archive
    with zipfile.ZipFile(archive) as package:
        for name in MODULES:
            member = f"amplifier_web/{name}.py"
            if (member not in package.namelist()
                    or package.read(member) != (ROOT / member).read_text(encoding="utf-8").encode("utf-8")):
                raise ValueError("Complete setup needs the bootstrap built from this producer's source")
    _regular(Path(host_archive))
    included = output / 'host.zip'
    shutil.copyfile(host_archive, included)
    with tempfile.TemporaryDirectory(prefix='.verified-host-', dir=output) as temporary:
        staged = stage_archive(included, Path(temporary) / 'payload',
            expected_archive_sha256=host_archive_sha256, expected_sha256=host_manifest_sha256, target=target)
    return {'version': staged['version'], 'source': staged['source'], 'target': target,
            'sha256': host_archive_sha256, 'manifestSha256': host_manifest_sha256}


def compose(*, archive, archive_sha256, target, output, compiler=None, sign_tool=None,
            client=None, client_manifest=None, prerequisite=None, prerequisite_manifest=None,
            host_archive=None, host_archive_sha256=None, host_manifest_sha256=None):
    if target not in {"windows-x86_64", "windows-aarch64"}:
        raise ValueError("Inno Setup requires a Windows target")
    archive, output = Path(archive), Path(output)
    metadata = bootstrap(archive, archive_sha256)
    complete = any(item is not None for item in (host_archive, host_archive_sha256, host_manifest_sha256))
    native_inputs = (client, client_manifest, prerequisite, prerequisite_manifest)
    if complete and (any(item is None for item in (host_archive, host_archive_sha256, host_manifest_sha256))
                     or not all(item is not None for item in native_inputs)):
        raise ValueError('Complete Windows setup needs the host archive, both checksums, native app and offline WebView2 installer.')
    asset = python_asset(target)
    output.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(archive, output / "bootstrap.pyz")
    shutil.copyfile(ROOT / "packaging/consumer/windows/setup.iss", output / "setup.iss")
    shutil.copyfile(branding("amplifier-windows.ico"), output / "amplifier-windows.ico")
    notices = output / "notices"
    notices.mkdir()
    shutil.copyfile(branding("LICENSE"), notices / "Amplifier-branding-LICENSE.txt")
    for name, expected in asset["notices"].items():
        source = ROOT / "packaging/consumer/python/notices" / TARGETS[target] / name
        if source.is_symlink() or digest(source) != expected:
            raise ValueError("The private interpreter's license notice changed")
        shutil.copyfile(source, notices / name)
    definitions = {"BootstrapVersion": metadata["version"], "Target": target,
                   "AllowedArchitecture": "arm64" if target == "windows-aarch64" else "x64compatible"}
    host = None
    if complete:
        host = _host(archive, host_archive, host_archive_sha256, host_manifest_sha256, output, target)
        definitions.update(HostArchiveSHA256=host_archive_sha256, HostManifestSHA256=host_manifest_sha256)
    else:
        definitions.update(PythonURL=asset['url'], PythonSHA256=asset['sha256'], PythonSize=asset['size'])
    sys.path.insert(0, str(ROOT))
    from amplifier_web.update_diagnostics import ERROR_TYPES
    definitions["FailureErrorTypes"] = "|" + "|".join(["-", *sorted(ERROR_TYPES)]) + "|"
    definitions["FailureOSCodes"] = "|" + "|".join(["-", *sorted(set(errno.errorcode.values()))]) + "|"
    desktop = None
    if any(value is not None for value in native_inputs):
        if not all(value is not None for value in native_inputs):
            raise ValueError('The native app and verified WebView2 prerequisite must be selected together.')
        desktop, runtime = _desktop(*native_inputs, output, target, complete=complete)
        definitions['DesktopManifestSHA256'] = desktop['manifestSha256']
        definitions['WebViewSHA256'] = runtime['sha256']
    if sign_tool:
        definitions["BootstrapSignTool"] = sign_tool
    (output / "selection.iss").write_text("".join(define(name, value) for name, value in definitions.items()))
    result = {"schemaVersion": 1, "kind": "windows-inno-complete-installer" if complete else "windows-inno-online-bootstrap", "target": target,
              "version": metadata["version"], "source": metadata["source"],
              "bootstrapSha256": archive_sha256,
              "compiled": False, "signed": False, "nativeInstallQualified": False}
    if complete:
        result.update(host=host, includesApplication=True)
    else:
        result['pythonArchiveSha256'] = asset['sha256']
    if desktop is not None:
        result["desktop"] = desktop
        result["webview2"] = runtime
    if compiler:
        subprocess.run([str(compiler), str(output / "setup.iss")], check=True, timeout=900 if complete else 180)
        executable = output / "output" / f"AmplifierSetup-{metadata['version']}-{target}.exe"
        if not executable.is_file():
            raise ValueError("Inno Setup did not produce its selected executable")
        result.update(compiled=True, file=str(executable), sha256=digest(executable))
        # A configured SignTool is not a verified Authenticode receipt.
    if digest(archive) != archive_sha256 or (complete and digest(output / 'host.zip') != host_archive_sha256):
        raise ValueError('The selected setup inputs changed during packaging')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--target", choices=("windows-x86_64", "windows-aarch64"), required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--compiler", type=Path)
    parser.add_argument("--client", type=Path)
    parser.add_argument("--client-manifest", type=Path)
    parser.add_argument("--prerequisite", type=Path)
    parser.add_argument("--prerequisite-manifest", type=Path)
    parser.add_argument("--host-archive", type=Path, help="Include this complete host ZIP for offline installation and repair")
    parser.add_argument("--host-archive-sha256")
    parser.add_argument("--host-manifest-sha256")
    parser.add_argument("--sign-tool", help="Inno SignTool name configured on the build machine")
    print(json.dumps(compose(**vars(parser.parse_args()))))


if __name__ == "__main__":
    main()
