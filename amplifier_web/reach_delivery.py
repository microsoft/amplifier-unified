"""Assemble the selected standalone caller through Amplifier Reach's public bootstrap."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from . import reach_bootstrap
from .errors import AppError


def validate_selection(content, implementation, *, selected_platform=None):
    """Read the app's original selection and the verbatim public bootstrap."""
    selection = json.loads(content)
    if (not isinstance(selection, dict) or selection.get('schema') != 1
            or selection.get('kind') != 'amplifier-reach-caller'):
        raise ValueError('Invalid component selection')
    if hashlib.sha256(implementation).hexdigest() != selection['bootstrap']['sha256']:
        raise ValueError('Selected bootstrap identity differs')
    release = selection['release']
    if release['source_revision'] != selection['source']['revision']:
        raise ValueError('Selected release source differs')
    reach_bootstrap.selection(release, selected_platform)
    return release


def _selected():
    packaged = Path(__file__).with_name('component_delivery') / 'reach.json'
    source = Path(__file__).resolve().parent.parent / 'components/reach.source.json'
    path = packaged if packaged.is_file() else source
    try:
        content = path.read_bytes()
        implementation = Path(reach_bootstrap.__file__).read_bytes()
        return validate_selection(content, implementation), hashlib.sha256(content).hexdigest()
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise AppError('The packaged Amplifier Reach caller could not be verified. Repair this Amplifier installation.',
                       409, code='computer_package_unavailable') from error


def selected_release():
    return _selected()[0]


def _packaged_asset(release, selection_sha256):
    from .consumer_updates import running_runtime
    from .consumer_composition import reach_archive
    from .consumer_bundles import _regular
    try:
        runtime = running_runtime()
        if runtime is None:
            # Source/developer deployments retain the public bootstrap route.
            # An invalid consumer receipt never becomes this path.
            return None
        record = reach_archive(runtime.manifest, selection_sha256)
        platform, asset = reach_bootstrap.selection(release)
        if (record['version'] != release['version'] or record['sourceRevision'] != release['source_revision']
                or record['platform'] != platform or record['archive']['sha256'] != asset['sha256']
                or record['archive']['size'] != asset['bytes']):
            raise ValueError('Packaged caller differs from the selected Reach release')
        path = runtime.folder / record['archive']['path']
        if path.resolve() != path or _regular(path).st_size != asset['bytes']:
            raise ValueError('Packaged caller archive is missing or redirected')
        return path
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise AppError('The included Amplifier Reach package could not be verified. Repair this Amplifier installation.',
                       409, code='computer_package_invalid') from error


def prepared_caller():
    """Return a verified cached caller without installing or starting anything."""
    try:
        installed = reach_bootstrap.inspect(selected_release())
        return installed['executable'] if installed else None
    except (AppError, reach_bootstrap.BootstrapError):
        return None


async def has_packaged_caller() -> bool:
    """Return True when running from a packaged consumer runtime with bundled Reach.

    Fails closed (returns True) if a packaged consumer runtime receipt/archive
    exists but fails verification, so startup never falls back to unprompted
    full-computer adoption on a packaged installation.
    """
    from .consumer_updates import running_runtime
    try:
        release, selection_sha256 = _selected()
    except AppError:
        try:
            return await asyncio.to_thread(running_runtime) is not None
        except Exception:
            return True
    try:
        asset = await asyncio.to_thread(_packaged_asset, release, selection_sha256)
        return asset is not None
    except AppError:
        return True
    except (OSError, ValueError):
        try:
            return await asyncio.to_thread(running_runtime) is not None
        except Exception:
            return True


async def ensure_packaged_caller():
    """Extract the already-bundled Amplifier Reach caller offline, never downloading.

    Strictly gated to packaged consumer runtimes; source/developer checkouts
    return None even if a cached caller happens to exist on disk.
    """
    try:
        release, selection_sha256 = _selected()
    except AppError:
        return None
    try:
        asset = await asyncio.to_thread(_packaged_asset, release, selection_sha256)
        if asset is None:
            return None
        installed = await asyncio.to_thread(reach_bootstrap.inspect, release)
        if installed:
            return installed['executable']
        installed = await asyncio.to_thread(reach_bootstrap.install, release, asset=asset)
        return installed['executable']
    except (AppError, reach_bootstrap.BootstrapError, OSError, ValueError):
        return None


async def ensure_caller():
    """Install the selected frozen package; its owner starts/reuses helpers separately."""
    release, selection_sha256 = _selected()
    asset = None
    try:
        installed = await asyncio.to_thread(reach_bootstrap.inspect, release)
        if installed:
            return installed['executable']
        asset = await asyncio.to_thread(_packaged_asset, release, selection_sha256)
        installed = await asyncio.to_thread(reach_bootstrap.install, release, asset=asset)
        return installed['executable']
    except reach_bootstrap.BootstrapError as error:
        if asset is not None:
            raise AppError('The included Amplifier Reach package could not be verified. Repair this Amplifier installation.',
                           409, code='computer_package_invalid') from error
        # An invalid cached package fails before download and remains preserved.
        # Retrying the network cannot repair it; keep the installer's specific
        # repair direction instead of presenting every failure as connectivity.
        raise AppError(f'Amplifier Reach setup could not verify its package. {error}',
                       409, code='computer_package_invalid') from error
    except (OSError, ValueError) as error:
        if asset is not None:
            raise AppError('The included Amplifier Reach package could not be installed. Repair this Amplifier installation.',
                           409, code='computer_package_invalid') from error
        raise AppError('Amplifier Reach could not be installed. The existing installation is unchanged. Check the download connection and try again.',
                       409, code='computer_install_failed') from error
