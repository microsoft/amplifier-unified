"""Public, anonymous release selection shared by setup and the running app.

Keep this module standard-library-only: the small bootstrap imports it before
the application exists. An operation captures one catalog selection; subsequent
downloads never reread a moving channel or resolve individual dependencies.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import ssl
import sys
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, Request, build_opener

from .consumer_bundles import TARGETS, _object, _regular
from .consumer_composition import (
    SHELL_PLATFORMS,
    native_version,
    validate_artifact,
    validate_recipe,
    validate_shell_artifact,
    validate_shell_entry,
    validate_shells_catalog,
)

CHANNELS = ("recommended", "preview", "experimental")
DEFAULT = "recommended"
CATALOG_URL = "https://raw.githubusercontent.com/microsoft/amplifier-unified/release-channels/channels.json"
SHELLS_URL = "https://raw.githubusercontent.com/microsoft/amplifier-unified/release-channels/shells.json"
MAX_METADATA = 128 * 1024
FILES = {"application": "application.zip", "runtime": "runtime.zip", "manifest": "manifest.json"}
DOWNLOAD_HOSTS = frozenset({"github.com", "raw.githubusercontent.com", "objects.githubusercontent.com",
                            "release-assets.githubusercontent.com"})


def channel(value):
    if not isinstance(value, str) or value not in CHANNELS:
        raise ValueError("Choose Recommended, Preview or Experimental updates.")
    return value


def target():
    system = {"win32": "windows", "darwin": "darwin", "linux": "linux"}.get(sys.platform)
    arch = {"aarch64": "aarch64", "arm64": "aarch64", "amd64": "x86_64", "x86_64": "x86_64"}.get(platform.machine().lower())
    selected = f"{system}-{arch}"
    if selected not in TARGETS:
        raise ValueError("Amplifier does not have a download for this computer.")
    return selected


def decode(raw, *, limit=MAX_METADATA):
    if not isinstance(raw, bytes) or len(raw) > limit:
        raise ValueError("Release metadata exceeds its size limit.")
    def constant(_):
        raise ValueError("Invalid release metadata number.")
    return json.loads(raw, object_pairs_hook=_object, parse_constant=constant)


def catalog(value):
    if (not isinstance(value, dict) or set(value) != {"schemaVersion", "kind", "channels"}
            or type(value["schemaVersion"]) is not int or value["schemaVersion"] != 1
            or value["kind"] != "amplifier-release-channels"
            or not isinstance(value["channels"], dict) or set(value["channels"]) != set(CHANNELS)):
        raise ValueError("The release channel listing is invalid.")
    channels = {}
    for name, entries in value["channels"].items():
        if not isinstance(entries, dict) or set(entries) - TARGETS:
            raise ValueError("The release channel lists an unknown computer type.")
        channels[name] = {key: validate_artifact(item) for key, item in entries.items()}
        if any(item["size"] > MAX_METADATA for item in channels[name].values()):
            raise ValueError("The release recipe exceeds its size limit.")
    return {**value, "channels": channels}


def _download_url(url):
    parts = urlsplit(url)
    if (parts.scheme != "https" or parts.hostname not in DOWNLOAD_HOSTS or parts.port not in {None, 443}
            or parts.username is not None or parts.password is not None or parts.fragment):
        raise ValueError("Release downloads require the public HTTPS download service.")
    return url


class _Redirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, url):
        _download_url(url)
        return super().redirect_request(request, fp, code, message, headers, url)


def _open(url):
    _download_url(url)
    context = ssl.create_default_context()
    # An installed host has bundled public roots as well as its system roots.
    # A bare interpreter still uses the platform trust store, never verify=False.
    try:
        import certifi
    except ImportError:
        pass
    else:
        context.load_verify_locations(certifi.where())
    opener = build_opener(HTTPSHandler(context=context), _Redirects())
    return opener.open(Request(url, headers={"User-Agent": "Amplifier-Unified-Setup", "Accept-Encoding": "identity"}), timeout=30)


def read_public(url, *, limit=MAX_METADATA):
    with _open(url) as response:
        raw = response.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("Release metadata exceeds its size limit.")
    return raw


def resolve(selected_channel=DEFAULT, *, platform_target=None, read=read_public):
    selected_channel = channel(selected_channel)
    platform_target = platform_target or target()
    listing = catalog(decode(read(CATALOG_URL)))
    item = listing["channels"][selected_channel].get(platform_target)
    if item is None:
        raise ValueError("This channel has no published download for this computer yet.")
    raw = read(item["url"])
    if len(raw) != item["size"] or hashlib.sha256(raw).hexdigest() != item["sha256"]:
        raise ValueError("The release recipe differs from the selected channel.")
    recipe = validate_recipe(decode(raw), target=platform_target)
    return {"channel": selected_channel, "artifact": item, "recipe": recipe}


def delivery(selection):
    recipe = validate_recipe(selection["recipe"])
    return {"kind": "composed", "recipe": recipe, "target": recipe["target"],
            "manifestSha256": recipe["manifest"]["sha256"]}


def compare(recipe, *, version, installed_recipe=None):
    """Compare host bytes; a native-only delivery never replaces the host."""
    recipe = validate_recipe(recipe)
    def number(value):
        if not isinstance(value, str) or not re.fullmatch(r"\d+\.\d+\.\d+", value):
            raise ValueError("The installed application version is invalid.")
        return tuple(map(int, value.split(".")))
    desired, current = number(recipe["version"]), number(version)
    if installed_recipe is not None:
        installed_recipe = validate_recipe(installed_recipe, target=recipe["target"])
        if recipe["sequence"] == installed_recipe["sequence"] and recipe != installed_recipe:
            raise ValueError("A published release sequence changed its packages.")
    if desired < current:
        return "ahead"
    if installed_recipe is not None:
        if recipe["sequence"] < installed_recipe["sequence"]:
            return "ahead"
        if all(recipe[key] == installed_recipe[key] for key in
               ("version", "revision", "target", "application", "runtime", "manifest")):
            return "current"
    return "update"


def compare_native(recipe, *, installed=None):
    """Compare an observed desktop receipt, never grant installation authority.

    None means one binding is absent, not headless or permission to install or
    remove an app. The caller owns receipt observation, sequence admission and
    replacement; this reader does not enable native maintenance by itself.
    """
    recipe = validate_recipe(recipe)
    native = recipe.get("native")
    if native is None or installed is None:
        return None
    from .consumer_composition import native_platform
    platform = native_platform(recipe["target"])
    if (not isinstance(installed, dict)
            or set(installed) != {"source", "version", "target", "manifestSha256", "entrypoint"}
            or installed["target"] != recipe["target"] or platform is None or installed["entrypoint"] != platform[2]
            or native_version(installed["version"]) is None
            or not isinstance(installed["source"], str) or not re.fullmatch(r"[a-f0-9]{40}", installed["source"])
            or not isinstance(installed["manifestSha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", installed["manifestSha256"])):
        raise ValueError("The installed native app selection is invalid.")
    if native_version(native["version"]) < native_version(installed["version"]):
        return "ahead"
    if all(native[key] == installed[key] for key in ("version", "source", "manifestSha256")):
        return "current"
    return "update"


def resolve_shell(selected_channel=DEFAULT, *, platform_target=None, read=read_public, url=SHELLS_URL):
    """Resolve one target from release-channels/shells.json; 404 or absent target returns None."""
    selected_channel = channel(selected_channel)
    platform_target = platform_target or target()
    try:
        raw = read(url)
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    catalog_data = validate_shells_catalog(decode(raw))
    entry = catalog_data["channels"][selected_channel].get(platform_target)
    return dict(entry) if entry is not None else None


def compare_shell(shell_entry, *, installed=None):
    """Compare an observed desktop receipt against a shells.json entry."""
    if shell_entry is None or installed is None:
        return None
    target_name = shell_entry.get("target")
    entry = validate_shell_entry(shell_entry, target=target_name)
    platform_info = SHELL_PLATFORMS.get(target_name.split("-", 1)[0])
    if (not isinstance(installed, dict)
            or set(installed) != {"source", "version", "target", "manifestSha256", "entrypoint"}
            or installed["target"] != target_name or platform_info is None
            or installed["entrypoint"] != platform_info[2]
            or native_version(installed["version"]) is None
            or not isinstance(installed["source"], str) or not re.fullmatch(r"[a-f0-9]{40}", installed["source"])
            or not isinstance(installed["manifestSha256"], str)
            or not re.fullmatch(r"[a-f0-9]{64}", installed["manifestSha256"])):
        raise ValueError("The installed native app selection is invalid.")
    if native_version(entry["version"]) < native_version(installed["version"]):
        return "ahead"
    if all(entry[key] == installed[key] for key in ("version", "source", "manifestSha256")):
        return "current"
    return "update"


def fetch_shell(artifact, destination, *, open_url=_open, cancelled=None):
    """Download one allowlisted shell installer into a new private file."""
    return _fetch_verified(validate_shell_artifact(artifact), destination, open_url=open_url, cancelled=cancelled)


def _report_progress(on_progress, downloaded, total):
    if on_progress is None:
        return
    try:
        on_progress(downloaded, total)
    except Exception:
        pass


def fetch(artifact, destination, *, open_url=None, cancelled=None, on_progress=None):
    """Download one exact asset into a new private file; never overwrite input."""
    return _fetch_verified(validate_artifact(artifact), destination,
                           open_url=_open if open_url is None else open_url,
                           cancelled=cancelled, on_progress=on_progress)


def _fetch_verified(artifact, destination, *, open_url=None, cancelled=None, on_progress=None):
    open_url = _open if open_url is None else open_url
    destination = Path(destination)
    temporary = destination.with_name(destination.name + ".part")
    if destination.exists() or destination.is_symlink():
        raise ValueError("This download already belongs to an earlier operation.")
    owned = False
    def continuing():
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('The release download was interrupted.')
    try:
        continuing()
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        owned = True
        size, checksum = 0, hashlib.sha256()
        with os.fdopen(fd, "wb") as output, open_url(artifact["url"]) as response:
            while True:
                continuing()
                chunk = response.read(1024 * 1024)
                continuing()
                if not chunk:
                    break
                size += len(chunk)
                if size > artifact["size"]:
                    raise ValueError("The download exceeds its selected size.")
                checksum.update(chunk)
                output.write(chunk)
                _report_progress(on_progress, size, artifact["size"])
            output.flush()
            os.fsync(output.fileno())
        if size != artifact["size"] or checksum.hexdigest() != artifact["sha256"]:
            raise ValueError("The download differs from the selected release.")
        # A hard link installs a name without replacing a raced destination.
        # Remove the temporary name before any reader enforces single-link files.
        os.link(temporary, destination)
        temporary.unlink()
        owned = False
        return destination
    finally:
        if owned:
            temporary.unlink(missing_ok=True)


def _reuse_runtime(artifact, source, destination, *, cancelled=None):
    """Copy selected bytes through the normal bounded digest-checking writer."""
    source = Path(source).absolute()
    try:
        if source.resolve() != source or _regular(source).st_size != artifact["size"]:
            return False
        fetch(artifact, destination, open_url=lambda _: source.open("rb"), cancelled=cancelled)
        return True
    except InterruptedError:
        raise
    except (OSError, ValueError):
        # Reuse is optional. Missing, changed or redirected retained inputs are
        # never authority; fetch the exact selected public artifact instead.
        return False


def download(recipe, folder, *, fetch_asset=fetch, cancelled=None, retained_runtime=None, on_progress=None):
    recipe = validate_recipe(recipe)
    folder = Path(folder).absolute()
    if folder.parent.resolve() != folder.parent:
        raise ValueError("Download storage cannot contain links.")
    folder.mkdir(mode=0o700, parents=True, exist_ok=False)
    # Own partial composed downloads too, so the existing retention owner can
    # reclaim exactly these inputs after cancellation or a later replacement.
    with os.fdopen(os.open(folder / "selection.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        json.dump({"schemaVersion": 1, "kind": "amplifier-release-download", "recipe": recipe}, output)
    total_bytes = sum(recipe[name]["size"] for name in FILES)
    completed_bytes = 0
    for name, filename in FILES.items():
        if cancelled is not None and cancelled.is_set():
            raise InterruptedError('The release download was interrupted.')
        if (name == "runtime" and retained_runtime is not None
                and _reuse_runtime(recipe[name], retained_runtime, folder / filename, cancelled=cancelled)):
            completed_bytes += recipe[name]["size"]
            _report_progress(on_progress, completed_bytes, total_bytes)
            continue
        kwargs = {'cancelled': cancelled} if cancelled is not None else {}
        if on_progress is not None and fetch_asset is fetch:
            base = completed_bytes
            kwargs['on_progress'] = lambda size, _total, _base=base: _report_progress(
                on_progress, _base + size, total_bytes)
        fetch_asset(recipe[name], folder / filename, **kwargs)
        completed_bytes += recipe[name]["size"]
        _report_progress(on_progress, completed_bytes, total_bytes)
    return folder
