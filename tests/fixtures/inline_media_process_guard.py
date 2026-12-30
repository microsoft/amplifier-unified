"""Fixture-only subprocess guard: exact, owned display readers are allowed."""
import asyncio
from contextvars import ContextVar
import os
from pathlib import Path
import re
import subprocess
import sys


def install(cache_home, forbidden, observed):
    home = Path(cache_home).resolve()
    original_exec, original_shell, original_popen = (
        asyncio.create_subprocess_exec, asyncio.create_subprocess_shell, subprocess.Popen)
    expected = ContextVar('inline_media_display_spawn', default=None)

    def valid(args, kwargs):
        if len(args) < 9 or args[0] != sys.executable:
            return False
        index = 1
        flags = []
        while index < len(args) and args[index] in {'-B', '-s'} and args[index] not in flags:
            flags.append(args[index])
            index += 1
        tail = args[index:]
        if (len(tail) != 8 or tail[0] != '-m'
                or tail[1] not in {'amplifier_web.history_projection_worker',
                                   'amplifier_web.shell_query_worker',
                                   'amplifier_web.event_window_worker'}):
            return False
        if tail[2] != '--spool' or tail[4] != '--cache-home' or tail[6:] != ('--memory-limit', '805306368'):
            return False
        expected_kwargs = dict(stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                               stderr=asyncio.subprocess.DEVNULL, limit=4096)
        if 'env' in kwargs:
            env = kwargs['env']
            if type(env) is not dict:
                return False
            inherited = dict(os.environ)
            allowed_envs = (
                {**inherited, 'AMPLIFIER_PROJECTION_INLINE_PIPE': '1'},
                {k: v for k, v in inherited.items() if k != 'AMPLIFIER_PROJECTION_INLINE_PIPE'},
            )
            if env not in allowed_envs:
                return False
            if {k: v for k, v in kwargs.items() if k != 'env'} != expected_kwargs:
                return False
        elif kwargs != expected_kwargs:
            return False
        try:
            spool, cache = Path(tail[3]), Path(tail[5])
            return (cache == home and cache.resolve(strict=True) == home
                    and spool.is_dir() and spool.resolve(strict=True) == spool
                    and spool.parent.parent == home
                    and spool.parent.name.startswith('projection-spool-')
                    and bool(re.fullmatch('[0-9a-f]{32}', spool.name)))
        except (OSError, TypeError, ValueError):
            return False

    async def guarded_exec(*args, **kwargs):
        if not valid(args, kwargs):
            return forbidden('subprocess')
        token = expected.set(args)
        try:
            process = await original_exec(*args, **kwargs)
            observed()
            return process
        finally:
            expected.reset(token)

    async def guarded_shell(*args, **kwargs):
        return forbidden('subprocess')

    class GuardedPopen(original_popen):
        # Keep Popen's class/typing contract: MCP imports Popen[bytes] while the
        # guard is installed. Construction still requires this task's exact
        # authorized asyncio spawn; a type annotation grants no permission.
        def __init__(self, args, *extra, **kwargs):
            if expected.get() is None or tuple(args) != expected.get():
                return forbidden('subprocess')
            super().__init__(args, *extra, **kwargs)

    asyncio.create_subprocess_exec = guarded_exec
    asyncio.create_subprocess_shell = guarded_shell
    subprocess.Popen = GuardedPopen

    def restore():
        asyncio.create_subprocess_exec = original_exec
        asyncio.create_subprocess_shell = original_shell
        subprocess.Popen = original_popen

    return restore
