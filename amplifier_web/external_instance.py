"""Owner-initiated Instance discovery. Remote descriptors never supply commands."""
from __future__ import annotations

import ipaddress
import json
from pathlib import Path
import re
import shutil
import ssl
from urllib.parse import urlsplit

import httpx

from .errors import AppError


def origin_url(value):
    parsed = urlsplit(value)
    try:
        loopback = ipaddress.ip_address(parsed.hostname or '').is_loopback
    except ValueError:
        loopback = parsed.hostname == 'localhost'
    if (parsed.scheme not in {'https', 'http'} or not parsed.hostname
            or parsed.username or parsed.password or parsed.query or parsed.fragment
            or parsed.path not in {'', '/'} or any(ord(c) < 33 for c in value)
            or parsed.scheme == 'http' and not loopback):
        raise AppError('Use an HTTPS Instance origin without credentials, path or query (HTTP discovery is loopback-only).', 400)
    return value.rstrip('/')


async def _document(client, url, headers):
    async with client.stream('GET', url, headers=headers) as response:
        response.raise_for_status()
        if response.is_redirect:
            raise ValueError('Redirected identity')
        body = bytearray()
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > 128_000:
                raise ValueError('Oversize descriptor')
        value = json.loads(body)
        if not isinstance(value, dict):
            raise ValueError('Invalid identity')
        return value


def _credential(reference):
    from .attachments import _snapshot_bytes
    path = Path(reference).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_file() or path.stat().st_size > 4096:
        raise ValueError('Invalid token file')
    token = _snapshot_bytes(path, {'size': path.stat().st_size}).decode('ascii').strip()
    if not token or any(ord(c) < 33 or ord(c) > 126 for c in token):
        raise ValueError('Invalid token')
    return token


def _identity(descriptor, expected):
    identity = descriptor.get('instance_id')
    bridge = descriptor.get('acp', {}).get('remote_bridge', {})
    if (descriptor.get('implementation', {}).get('name') != 'agent-instance'
            or not isinstance(identity, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', identity)
            or bridge.get('profile') != 'agent-instance.wss/1' or bridge.get('path') != 'api/v1/acp'):
        raise ValueError('Not an Instance descriptor')
    if expected and expected != identity:
        raise AppError('This endpoint is not the expected Instance. Nothing was enrolled.', 409)
    return identity


async def discover(args):
    base = origin_url(args['url'])
    headers, verify = {}, True
    try:
        if args.get('caFile'):
            verify = ssl.create_default_context(cafile=args['caFile'])
        if args.get('tokenFile'):
            _credential(args['tokenFile'])
        if reference := args.get('observeTokenFile') or args.get('tokenFile'):
            headers['Authorization'] = 'Bearer ' + _credential(reference)
        async with httpx.AsyncClient(verify=verify, timeout=10, follow_redirects=False, trust_env=False) as client:
            descriptor = await _document(client, base + '/api/v1/descriptor', headers)
            identity = _identity(descriptor, args.get('expectedInstanceId'))
            status = await _document(client, base + '/api/v1/status', headers)
            if status.get('instance_id') != identity:
                raise ValueError('Identity changed during discovery')
            name = status.get('name')
            if not isinstance(name, str) or not name.strip() or len(name) > 200:
                raise ValueError('Invalid name')
    except AppError:
        raise
    except (OSError, ValueError, TypeError, AttributeError, httpx.HTTPError):
        # Neither response bodies, tokens, filenames nor arbitrary server errors escape.
        raise AppError('Instance discovery failed. Check the address, trusted certificate and scoped observe credential.', 409) from None
    return _proposal(args, base, identity, name)


def _proposal(args, base, identity, name):
    executable = shutil.which('agent-instance')
    blockers = []
    if not executable:
        blockers.append('Install the native agent-instance ACP bridge on this Unified host.')
    if not base.startswith('https:'):
        blockers.append('Instance ACP attachment requires HTTPS; loopback HTTP supports discovery only.')
    if not args.get('tokenFile'):
        blockers.append('Choose a private token file with ACP scope for the native bridge.')
    if args.get('caFile'):
        blockers.append('The native ACP bridge needs its own trusted certificate configuration; discovery CA trust alone does not configure it.')
    entry = {'id': args.get('id') or identity, 'label': name, 'instanceId': identity,
             'command': executable or 'agent-instance', 'args': ['acp', '--url', base]}
    if args.get('tokenFile'):
        if not Path(args['tokenFile']).expanduser().is_absolute():
            raise AppError('Choose an absolute private ACP token-file reference.', 400)
        entry['args'].extend(['--token-file', str(Path(args['tokenFile']).expanduser().absolute())])
    return {'instance': {'instanceId': identity, 'name': name, 'url': base,
                         'implementation': 'agent-instance', 'transport': 'agent-instance.wss/1'},
            'entry': entry, 'attachmentVerified': False, 'blockers': blockers, 'saved': False}