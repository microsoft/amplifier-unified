"""Fixture protocol checks; real packaged-worker acceptance stays in its guest."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest

from test_service import Runtime


FIXTURE = Path(__file__).parent / 'fixtures/consumer_first_chat.py'


@pytest.fixture
def probe():
    # Importing the reusable fixture must not parse CLI input or start a host.
    return runpy.run_path(str(FIXTURE))


def response(fixture, path='/v1/responses', method='POST'):
    connection = http.client.HTTPConnection('127.0.0.1', fixture.server.server_port, timeout=5)
    try:
        connection.request(method, path, json.dumps({'model': 'gpt-4.1-mini', 'input': []}))
        reply = connection.getresponse()
        return reply.status, json.loads(reply.read())
    finally:
        connection.close()


def test_default_synthetic_inference_preserves_protocol(probe):
    fixture = probe['InferenceFixture']().start()
    try:
        assert response(fixture, '/v1/models', 'GET')[1]['data'][0]['id'] == 'gpt-4.1-mini'
        assert response(fixture, '/v1/responses/input_tokens')[1]['input_tokens'] == 2000
        status, body = response(fixture)
        assert status == 200 and body['status'] == 'completed'
        assert body['output'][0]['content'][0]['text'] == probe['MARKER']
        assert body['usage']['total_tokens'] == 2010
        assert len(fixture.requests) == 3 and not fixture.timed_out
    finally:
        fixture.close()
    assert not fixture.thread.is_alive()


def test_written_default_settings_are_the_original_work_provider_shape(probe, tmp_path):
    import yaml
    probe['write_synthetic_settings'](tmp_path, 18463)
    value = yaml.safe_load((tmp_path / 'settings.yaml').read_text())
    assert value == {'bundle': {'active': 'work'}, 'config': {'providers': [{
        'module': 'provider-openai',
        'source': 'git+https://github.com/microsoft/amplifier-module-provider-openai@main',
        'config': {'api_key': 'consumer-unused-synthetic-key',
                   'default_model': 'gpt-4.1-mini',
                   'base_url': 'http://127.0.0.1:18463/v1',
                   'use_streaming': False, 'max_retries': 0}}]}}


def test_actual_provider_request_stays_held_until_release(probe):
    fixture = probe['InferenceFixture'](held=True).start()
    try:
        with ThreadPoolExecutor() as executor:
            pending = executor.submit(response, fixture)
            assert fixture.entered.wait(2) and not pending.done()
            fixture.release.set()
            assert pending.result(timeout=2)[0] == 200
        assert len(fixture.requests) == 1 and not fixture.timed_out
    finally:
        fixture.close()


def test_expired_hold_is_a_failure_not_a_successful_response(probe):
    fixture = probe['InferenceFixture'](held=True, hold_timeout=.02).start()
    try:
        status, body = response(fixture)
        assert status == 503 and 'error' in body and fixture.timed_out
    finally:
        fixture.close()


@pytest.mark.parametrize('timeout', [0, -1, 91])
def test_hold_bound_cannot_expand(probe, timeout):
    with pytest.raises(ValueError, match='bounded'):
        probe['InferenceFixture'](hold_timeout=timeout)


def test_packaged_cli_is_default_and_lifecycle_is_linux_only(probe, monkeypatch):
    args = ['--payload', '/owned/runtime', '--manifest-sha256', 'a' * 64, '--output', '/owned/result']
    assert not probe['arguments'](args).lifecycle_wait
    monkeypatch.setattr('sys.platform', 'darwin')
    with pytest.raises(SystemExit):
        probe['arguments']([*args, '--lifecycle-wait'])


async def test_controlled_target_cannot_enter_an_active_update_owner(probe, tmp_path):
    from amplifier_web.service import AppService
    from amplifier_web.updates import UpdateManager
    service = AppService(tmp_path / 'app', Runtime(), workspace=tmp_path)
    service.update_manager = UpdateManager(service)
    service.state['updates']['application']['canInstall'] = True
    try:
        await service.update_manager.lock.acquire()
        with pytest.raises(RuntimeError, match='replacement disabled'):
            probe['controlled_prepared_target'](service)
        assert not service.state['updates'].get('pendingApp')
        service.update_manager.lock.release()
        before = {path.relative_to(tmp_path) for path in tmp_path.rglob('*')}
        target = probe['controlled_prepared_target'](service)
        after = {path.relative_to(tmp_path) for path in tmp_path.rglob('*')}
        assert target['attemptId'].startswith('synthetic-target-')
        assert before == after  # No generation directory or installation receipt.
        with pytest.raises(RuntimeError, match='replacement disabled'):
            probe['controlled_prepared_target'](service)
    finally:
        await service.close()


class ProtocolRuntime(Runtime):
    """Only tests fixture HTTP/persistence wiring; never packaged-worker proof."""
    def __init__(self, inference, marker):
        super().__init__()
        self.inference, self.marker = inference, marker
        self.workers, self.tasks = {}, []

    def _consumer_runtime(self, *args, **kwargs):
        return SimpleNamespace(python='synthetic-fixture-interpreter')

    def _command(self, *args, **kwargs):
        return ['synthetic-fixture-interpreter']

    async def send(self, session, text, input_id, emit):
        sid = session['id']
        ready = asyncio.get_running_loop().create_future()
        ready.set_result({'fixtureProtocolOnly': True})
        self.workers[sid] = {'process': SimpleNamespace(pid=1234, returncode=None),
                             'runtimeOwnerId': 'fixture-protocol-only', 'ready': ready}

        async def finish():
            await emit('runtime.generation', {'sessionId': sid, 'event': 'generation.started',
                'generation_id': 'fixture-generation', 'input_ids': [input_id], 'active_job_ids': []})
            status, body = await asyncio.to_thread(response, self.inference)
            assert status == 200
            await emit('assistant.message', {'sessionId': sid, 'text': self.marker, 'inputId': input_id})
            await emit('runtime.generation', {'sessionId': sid, 'event': 'generation.finished',
                'generation_id': 'fixture-generation', 'input_ids': [input_id], 'text': self.marker,
                'active_job_ids': [], 'disposition': 'manager_turn_finished'})
            await emit('runtime.status', {'sessionId': sid, 'status': 'idle'})

        self.tasks.append(asyncio.create_task(finish()))
        return {'accepted': True}

    async def close(self):
        self.inference.release.set()
        await asyncio.gather(*self.tasks)
        for row in self.workers.values():
            row['process'].returncode = 0


async def test_lifecycle_driver_uses_real_authenticated_routes_and_persisted_actions(probe, tmp_path):
    from aiohttp import web
    from amplifier_web.deployment import load_server_config, save_server_config
    from amplifier_web.server import create_app
    import socket
    inference = probe['InferenceFixture'](held=True).start()
    runtime = ProtocolRuntime(inference, probe['MARKER'])
    home = tmp_path / 'app'
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    listener = socket.socket()
    listener.bind(('127.0.0.1', 0)); listener.listen(); listener.setblocking(False)
    port = listener.getsockname()[1]
    config = load_server_config(home)
    config['port'] = port
    save_server_config(home, config)
    app = await create_app(home, workspace=workspace, runtime=runtime, voice=False,
        background_work=False, background_updates=False, preload_providers=False)
    app['service'].state['updates']['application']['canInstall'] = True
    runner = web.AppRunner(app)
    await runner.setup()
    await web.SockSite(runner, listener).start()
    try:
        result = {}
        await probe['exercise_wait_actions'](app, port, workspace, inference, result)
        assert result['admissionRefusals'] == 2 and result['staleCancelRefused']
        assert result['completedGenerations'] == result['providerRequestCount'] == 1
        assert result['draftUnchanged'] and result['protectedStopAndQueueUnchanged']
    finally:
        inference.release.set()
        await runner.cleanup()
        listener.close()
        inference.close()
