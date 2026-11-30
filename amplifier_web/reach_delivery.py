"""Assemble the selected standalone caller through Amplifier Reach's public bootstrap."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

from . import reach_bootstrap
from .errors import AppError


def selected_release():
    packaged = Path(__file__).with_name('component_delivery') / 'reach.json'
    source = Path(__file__).resolve().parent.parent / 'components/reach.source.json'
    path = packaged if packaged.is_file() else source
    try:
        selection = json.loads(path.read_text(encoding='utf-8'))
        if selection.get('schema') != 1 or selection.get('kind') != 'amplifier-reach-caller':
            raise ValueError('Invalid component selection')
        implementation = Path(reach_bootstrap.__file__).read_bytes()
        if hashlib.sha256(implementation).hexdigest() != selection['bootstrap']['sha256']:
            raise ValueError('Selected bootstrap identity differs')
        release = selection['release']
        if release['source_revision'] != selection['source']['revision']:
            raise ValueError('Selected release source differs')
        reach_bootstrap.selection(release)
        return release
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise AppError('The packaged Amplifier Reach caller could not be verified. Repair this Amplifier installation.',
                       409, code='computer_package_unavailable') from error


def prepared_caller():
    """Return a verified cached caller without installing or starting anything."""
    try:
        installed = reach_bootstrap.inspect(selected_release())
        return installed['executable'] if installed else None
    except (AppError, reach_bootstrap.BootstrapError):
        return None


async def ensure_caller():
    """Install the selected frozen package; its owner starts/reuses helpers separately."""
    release = selected_release()
    try:
        installed = await asyncio.to_thread(reach_bootstrap.install, release)
        return installed['executable']
    except reach_bootstrap.BootstrapError as error:
        # An invalid cached package fails before download and remains preserved.
        # Retrying the network cannot repair it; keep the installer's specific
        # repair direction instead of presenting every failure as connectivity.
        raise AppError(f'Amplifier Reach setup could not verify its package. {error}',
                       409, code='computer_package_invalid') from error
    except (OSError, ValueError) as error:
        raise AppError('Amplifier Reach could not be installed. The existing installation is unchanged. Check the download connection and try again.',
                       409, code='computer_install_failed') from error
