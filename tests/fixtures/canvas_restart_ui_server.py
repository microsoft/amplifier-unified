"""Disposable production host that can restart over the same test directory."""
import asyncio
import json
import os
from pathlib import Path
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from empty_host_ui_server import Runtime


async def main(home, port):
    os.environ.update(AMPLIFIER_HOME=str(home / 'shared-settings'),
                      AMPLIFIER_WEB_HOME=str(home / 'app'),
                      AMPLIFIER_SESSION_STATE_HOME=str(home / 'sessions'))
    from aiohttp import web
    import socket
    from amplifier_web.server import create_app
    workspace = home / 'workspace'
    workspace.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(('127.0.0.1', port))
    sock.listen(128)
    port = sock.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    app = await create_app(home / 'app', workspace=str(workspace), runtime=Runtime(),
                           voice=False, background_updates=False, preload_providers=False,
                           server_config={'port': port})
    app['control_token'] = 'fixture-browser-control-token'
    app['allowed_origins'] = app['allowed_origins'] | {url}
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.SockSite(runner, sock)
    await site.start()
    stopped = asyncio.Event()
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, stopped.set)
    print(json.dumps({'url': url}), flush=True)
    try:
        await stopped.wait()
    finally:
        await runner.cleanup()


if __name__ == '__main__':
    asyncio.run(main(Path(sys.argv[1]), int(sys.argv[2])))
