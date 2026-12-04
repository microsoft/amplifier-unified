"""Private one-use enrollment grants and revocable native-client credentials."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from contextlib import contextmanager, ExitStack

from filelock import FileLock

from .auth import auth_dir
from .deployment import write_private

GRANT_TTL = 30 * 60
MAX_DEVICES = 100


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


class TerminalDevices:
    def __init__(self, data_dir, *, create=True):
        from pathlib import Path
        self.home = Path(data_dir)
        self.path = (auth_dir(data_dir) if create else self.home / 'config' / 'auth') / 'terminal-devices.json'
        self.streams = {}

    def clean_start_snapshot(self):
        from .clean_start_reset import private_snapshot
        return private_snapshot(self.path, self.home)

    def clean_start(self, expected):
        """Revoke this installation's devices and one-use enrollment grants."""
        from .clean_start_reset import require_snapshot
        require_snapshot(self.path, self.home, expected)
        if expected['content'] is not None:
            with self.transaction() as state:
                require_snapshot(self.path, self.home, expected)
                state['devices'].clear()
                state['grants'].clear()
            from .reset_retention import _sync_directory
            _sync_directory(self.path.parent)
        for tasks in tuple(self.streams.values()):
            for task in tuple(tasks):
                if task is not asyncio.current_task():
                    task.cancel()

    def read(self):
        if os.name == 'nt':
            from .windows_files import directory
            try:
                with directory(self.path.parent, owned_root=self.home, create=False) as pinned:
                    return json.loads(pinned.read_private(self.path.name, limit=1024*1024))
            except FileNotFoundError:
                return {'grants': {}, 'devices': {}}
        if not self.path.exists():
            return {'grants': {}, 'devices': {}}
        return json.loads(self.path.read_text())

    @contextmanager
    def transaction(self):
        with ExitStack() as stack:
            if os.name == 'nt':
                from .windows_files import directory
                pinned = stack.enter_context(directory(self.path.parent, owned_root=self.home, create=True))
                stack.enter_context(pinned.lock_file(self.path.name + '.lock'))
            lock_options = {'preserve_lock_file': True} if os.name == 'nt' else {}
            stack.enter_context(FileLock(str(self.path) + '.lock', **lock_options))
            state = self.read()
            yield state
            write_private(self.path, json.dumps(state), owned_root=self.home)

    def grant(self, name, identity):
        secret = secrets.token_urlsafe(32)
        expires = int(time.time()) + GRANT_TTL
        with self.transaction() as state:
            state['grants'] = {k: v for k, v in state['grants'].items() if v['expiresAt'] > time.time()}
            if len(state['grants']) >= 20:
                raise ValueError('Too many pending installers. Wait for one to expire before preparing another.')
            if len(state['devices']) >= MAX_DEVICES:
                raise ValueError('Remove an unused terminal connection before adding another.')
            state['grants'][identity] = {'digest': digest(secret), 'name': name, 'expiresAt': expires}
        return identity + '.' + secret, expires

    def redeem(self, grant):
        if not isinstance(grant, str) or not re.fullmatch(r'[a-f0-9]{32}\.[A-Za-z0-9_-]{43}', grant):
            raise ValueError('Setup expired or was already used. Download a new setup file.')
        identity, secret = grant.split('.')
        # Enrollment retries can reuse a preparation ID after its receipt expires.
        # A newly installed device must never replace an older device's credential.
        device_id = secrets.token_hex(16)
        token = 'amt_' + device_id + '.' + secrets.token_urlsafe(48)
        with self.transaction() as state:
            row = state['grants'].get(identity)
            if not row or row['expiresAt'] <= time.time() or not hmac.compare_digest(row['digest'], digest(secret)):
                raise ValueError('Setup expired or was already used. Download a new setup file.')
            if len(state['devices']) >= MAX_DEVICES:
                raise ValueError('Remove an unused terminal connection before adding another.')
            state['devices'][device_id] = {'id': device_id, 'name': row['name'], 'digest': digest(token), 'createdAt': int(time.time()), 'setupId': identity, 'setupExpiresAt': row['expiresAt']}
            del state['grants'][identity]
        return {'id': device_id, 'token': token}

    def identify(self, token):
        if not re.fullmatch(r'(?:amt|amc|amd)_[a-f0-9]{32}\.[A-Za-z0-9_-]{64}', token):
            return None
        identity = token[4:].split('.')[0]
        row = self.read()['devices'].get(identity)
        # Distinct token families keep restricted credentials fail-closed on older hosts.
        expected_scope = {'amc_': 'companion-v1', 'amd_': 'device-v1'}.get(token[:4])
        if not row or row.get('scope') != expected_scope:
            return None
        current = hmac.compare_digest(row['digest'], digest(token))
        previous = (expected_scope == 'device-v1' and row.get('previousUntil', 0) > time.time()
                    and hmac.compare_digest(row.get('previousDigest', ''), digest(token)))
        return identity if current or previous else None

    def listing(self):
        return [{k: row[k] for k in ('id', 'name', 'createdAt', 'setupId', 'setupExpiresAt', 'scope', 'appId', 'grants') if k in row}
                for row in self.read()['devices'].values()]

    def revoke(self, identity):
        with self.transaction() as state:
            state['devices'].pop(identity, None)
            state['grants'].pop(identity, None)
        # Cancel the HTTP/SSE observers. Accepted commands have their own shielded
        # service task; removing a client credential must not stop session work.
        for task in tuple(self.streams.get(identity, ())):
            if task is not asyncio.current_task():
                task.cancel()

    @contextmanager
    def connection(self, identity):
        task = asyncio.current_task()
        self.streams.setdefault(identity, set()).add(task)
        try:
            yield
        finally:
            self.streams[identity].discard(task)
            if not self.streams[identity]:
                del self.streams[identity]
