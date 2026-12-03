from unittest.mock import AsyncMock
import json
import errno
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from amplifier_web import consumer_online, consumer_online_setup
from amplifier_web import consumer_setup_operations as operations
from test_consumer_setup_operations import selected  # noqa: F401
from test_consumer_setup_discovery import account  # noqa: F401
from test_consumer_installation import delivery  # noqa: F401


def offered(request, *, kind="fresh", status="available", channel="recommended"):
    found = {"schemaVersion": 1, "ok": True, "kind": kind, "status": status,
             "selection": {"schemaVersion": 1, "identity": "a" * 64}, "channel": channel}
    if request["action"] != "plan":
        return found
    return consumer_online_setup.plan_result(request, found, {"test": "original"}, None)


@pytest.mark.parametrize("response,exit_code", [
    ({"schemaVersion": 1, "ok": True, "status": "installed"}, 0),
    ({"schemaVersion": 1, "ok": False, "status": "unknown"}, 1),
])
def test_backend_keeps_its_result_after_multiple_valid_phases(monkeypatch, tmp_path, response, exit_code):
    # Both backend phases fit their own 1800-second bounds; their sum does not.
    phase_seconds = (1500, 600)

    def completed(command, **kwargs):
        budget = kwargs.get("timeout")
        if budget is not None and sum(phase_seconds) > budget:
            raise subprocess.TimeoutExpired(command, budget)
        return subprocess.CompletedProcess(command, exit_code, json.dumps(response), "")

    monkeypatch.setattr(consumer_online.subprocess, "run", completed)
    request = {"schemaVersion": 1, "action": "install"}
    assert consumer_online._backend(tmp_path / "python", request, tmp_path / "request.json") == response


@pytest.mark.skipif(os.name == "nt", reason="POSIX temporary-directory aliases")
@pytest.mark.parametrize("saved_channel", ["recommended", "preview"])
@pytest.mark.parametrize("discovery_status", ["ready", "repair-available"])
def test_online_setup_composes_under_an_aliased_system_temp(monkeypatch, tmp_path, saved_channel, discovery_status):
    from test_consumer_composition import selected as package

    inputs = tmp_path / "inputs"
    inputs.mkdir()
    app, runtime, manifest, recipe, _, _ = package(inputs, target="darwin-aarch64")
    physical = tmp_path.resolve() / "private-tmp"
    physical.mkdir()
    alias = tmp_path / "tmp"
    alias.symlink_to(physical, target_is_directory=True)
    # The composition boundary must still reject a caller-supplied linked parent.
    with pytest.raises(ValueError, match="Composition parent cannot contain links"):
        consumer_online.compose(app, runtime, manifest, alias / "unsafe", recipe=recipe)

    monkeypatch.setattr(consumer_online.tempfile, "tempdir", str(alias))
    monkeypatch.setattr(consumer_online.channels, "resolve", lambda channel: {
        "channel": channel, "recipe": recipe, "artifact": recipe["application"]})

    def download(_, folder):
        folder.mkdir()
        for original, name in ((app, "application.zip"), (runtime, "runtime.zip"),
                               (manifest, "manifest.json")):
            shutil.copyfile(original, folder / name)
        return folder

    monkeypatch.setattr(consumer_online.channels, "download", download)
    calls = []

    def backend(python, request, request_path):
        # Real composition has completed before discovery or installation is called.
        assert Path(python).is_file()
        assert Path(python).resolve() == Path(python)
        assert Path(python).is_relative_to(physical)
        calls.append(dict(request))
        if request["action"] == "discover":
            return {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": discovery_status,
                    "channel": saved_channel}
        if request["action"] == "plan":
            return offered(request, kind="consumer", status=discovery_status, channel=saved_channel)
        assert request['yes'] is True and request['repair'] is True
        return {"schemaVersion": 1, "ok": True, "status": "installed"}

    monkeypatch.setattr(consumer_online, "_backend", backend)
    destination = str(tmp_path / "existing-installation")
    result = consumer_online.install(SimpleNamespace(channel=None, destination=destination,
        yes=True, json=True, repair=True, adopt_existing=False, make_shared_private=False,
        no_start=False, no_open=True))
    assert result["status"] == "installed" and result["channel"] == saved_channel
    assert [call["action"] for call in calls] == ["discover", "plan", "install"]
    assert all(call["destination"] == destination for call in calls)
    assert alias.is_symlink() and list(physical.iterdir()) == []


async def test_reopening_unknown_setup_never_activates(monkeypatch):
    found = {"schemaVersion": 1, "ok": True, "kind": "consumer", "status": "unknown", "operation": {"id": "a" * 32}}
    monkeypatch.setattr(operations, "discover", AsyncMock(return_value=found))
    monkeypatch.setattr(operations, '_handle', lambda _: (None, {'releaseChannel': 'recommended'}))
    monkeypatch.setattr(operations, "prepare", AsyncMock(side_effect=AssertionError("must not prepare")))
    result = await consumer_online_setup.run({"schemaVersion": 1, "action": "install", "destination": "/owned",
        "channel": "recommended", "yes": True})
    assert result["status"] == "unknown"


async def test_setup_offer_is_required_and_privacy_is_separate(monkeypatch):
    found = {"schemaVersion": 1, "ok": True, "kind": "script", "status": "available", "sharedFolderPrivacy": {"path": "/owned/shared"}}
    monkeypatch.setattr(operations, "discover", AsyncMock(return_value=found))
    monkeypatch.setattr(operations, "prepare", AsyncMock(side_effect=AssertionError("must not prepare")))
    value = {"schemaVersion": 1, "action": "install", "destination": "/owned", "channel": "recommended"}
    assert (await consumer_online_setup.run(value))["status"] == "confirmation-required"
    result = await consumer_online_setup.run({**value, "yes": True})
    assert result["status"] == "confirmation-required" and "private" in result["message"]


def test_json_result_is_one_private_new_file(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(consumer_online, "install", lambda args: {"schemaVersion": 1, "ok": True, "status": "installed"})
    result = tmp_path / "result.json"
    assert consumer_online.main(["--yes", "--json", "--result-file", str(result)]) == 0
    assert result.read_text() == capsys.readouterr().out
    original = result.read_bytes()
    assert consumer_online.main(["--yes", "--json", "--result-file", str(result)]) == 1
    output = capsys.readouterr()
    outcome = json.loads(output.out)
    assert outcome['ok'] is True and outcome['status'] == 'installed'
    assert outcome['resultFileError']['failurePhase'] == 'result-write'
    assert outcome['resultFileError']['osError'] == 'EEXIST'
    assert output.err.startswith('AmplifierSetupFailure|result-write|')
    assert result.read_bytes() == original


@pytest.mark.parametrize("status", ["unknown", "waiting", "confirmation-required"])
def test_unfinished_setup_is_not_exit_success(monkeypatch, status):
    monkeypatch.setattr(consumer_online, "install", lambda args: {"schemaVersion": 1, "ok": True, "status": status})
    assert consumer_online.main(["--json"]) == 2


async def test_explicit_reopen_continues_only_same_known_prepared_release(selected):
    root, request, calls = selected
    prepared = await operations.prepare({**request, 'releaseChannel': 'preview'})
    value = {'schemaVersion': 1, 'action': 'install', 'destination': str(root),
             'channel': 'preview', 'yes': True, 'noOpen': True,
             **{key: request[key] for key in ('version', 'revision', 'delivery')}}
    changed = await consumer_online_setup.run({**value, 'revision': '0' * 40})
    assert changed['status'] == 'prepared'
    assert changed['channel'] == 'preview'
    result = await consumer_online_setup.run(value)
    assert result['status'] == 'installed'
    assert result['operation'] == prepared['operation']
    assert len(calls) == 2


@pytest.fixture
def bootstrap_inputs(monkeypatch, tmp_path):
    if hasattr(os, 'getuid'):
        monkeypatch.setattr(consumer_online.os, 'getuid', lambda: tmp_path.stat().st_uid)
    recipe = {'version': '1.2.3', 'revision': 'a' * 40, 'target': 'windows-x86_64', 'sequence': 3}
    selection = {'channel': 'recommended', 'recipe': recipe, 'artifact': {'url': 'unused'}}
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda _: selection)
    monkeypatch.setattr(consumer_online.channels, 'delivery', lambda _: {})
    monkeypatch.setattr(consumer_online, '_prepare', lambda *args:
                        (tmp_path, {'python': str(tmp_path / 'python'), 'directory': str(tmp_path)}))
    return ['--yes', '--json', '--destination', str(tmp_path / 'installed'),
            '--result-file', str(tmp_path / 'result.json')]


@pytest.mark.parametrize('phase', ['resolve', 'prepare', 'discover', 'plan', 'install'])
def test_bootstrap_reports_actual_phase_without_private_error_text(bootstrap_inputs, monkeypatch, tmp_path, capsys, phase):
    def fail(*args):
        raise PermissionError(errno.EACCES, 'secret-token=https://account:secret@private.example', '/private/person')

    if phase == 'resolve':
        monkeypatch.setattr(consumer_online.channels, 'resolve', fail)
    elif phase == 'prepare':
        monkeypatch.setattr(consumer_online, '_prepare', fail)
    else:
        def backend(python, request, path):
            if request['action'] == phase:
                fail()
            return offered(request)
        monkeypatch.setattr(consumer_online, '_backend', backend)
    assert consumer_online.main(bootstrap_inputs) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert json.loads((tmp_path / 'result.json').read_bytes()) == result
    assert result['failurePhase'] == phase and result['errorType'] == 'PermissionError'
    assert result['osError'] == 'EACCES'
    owner = 'prepare' if phase == 'prepare' else 'install'
    assert result['failureLocation'].startswith(f'amplifier_web.consumer_online:{owner}:')
    assert output.err.startswith(f'AmplifierSetupFailure|{phase}|PermissionError|EACCES|')
    assert output.err.count('\n') == 1
    for private in ('secret-token', 'private.example', '/private/person'):
        assert private not in output.out + output.err


@pytest.mark.parametrize('action', ['discover', 'install'])
def test_backend_exception_facts_reach_bootstrap_log(bootstrap_inputs, monkeypatch, tmp_path, capsys, action):
    async def failed(value):
        raise PermissionError(errno.EACCES, 'private-message', '/private/file')
    monkeypatch.setattr(consumer_online_setup, 'run', failed)
    request = tmp_path / 'backend.json'
    request.write_text(json.dumps({'schemaVersion': 1, 'action': action}))
    assert consumer_online_setup.main(['--request', str(request)]) == 1
    result = json.loads(capsys.readouterr().out)
    assert result['failurePhase'] == action and result['osError'] == 'EACCES'

    def child(command, **kwargs):
        body = json.loads(Path(command[-1]).read_bytes())
        response = result if body['action'] == action else offered(body)
        return subprocess.CompletedProcess(command, 1 if response is result else 0, json.dumps(response), 'private stderr')
    # Keep the real request/result subprocess boundary for the backend facts.
    monkeypatch.setattr(consumer_online.subprocess, 'run', child)
    assert consumer_online.main(bootstrap_inputs) == 1
    output = capsys.readouterr()
    forwarded = json.loads(output.out)
    assert all(forwarded[key] == result[key] for key in result)
    assert output.err.startswith(f'AmplifierSetupFailure|{action}|PermissionError|EACCES|')
    assert 'private' not in output.err


@pytest.mark.parametrize('value', [None, [], 'private-value', 'EACCES\nsecret', 'amplifier_web.x:fn:1|secret'])
def test_failure_log_projection_excludes_noncanonical_values(value):
    assert consumer_online._failure_line({'failurePhase': 'install', 'errorType': value,
        'osError': value, 'failureLocation': value, 'message': 'private', 'stdout': 'private'}) == (
        'AmplifierSetupFailure|install|-|-|-')
    assert consumer_online._failure_line({'failurePhase': value}) is None


def test_reporting_failure_keeps_prior_failed_outcome_and_never_replays(monkeypatch, tmp_path, capsys):
    calls = []
    original = {'schemaVersion': 1, 'ok': False, 'status': 'unknown', 'failurePhase': 'install',
                'operation': {'id': 'a' * 32}, 'errorType': 'RuntimeError'}
    def install(args):
        calls.append('install')
        return original
    monkeypatch.setattr(consumer_online, 'install', install)
    path = tmp_path / 'existing.json'
    path.write_text('earlier result')
    assert consumer_online.main(['--json', '--result-file', str(path)]) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert all(result[key] == value for key, value in original.items())
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert output.err.startswith('AmplifierSetupFailure|result-write|')
    assert path.read_text() == 'earlier result' and calls == ['install']


def test_human_entry_without_result_file_does_not_show_diagnostic_marker(monkeypatch, capsys):
    def failed(args):
        raise OSError(errno.EACCES, 'private-message')
    monkeypatch.setattr(consumer_online, 'install', failed)
    assert consumer_online.main(['--yes']) == 1
    output = capsys.readouterr()
    assert output.err == '' and 'private-message' not in output.out


@pytest.fixture
def pipe_exchange(bootstrap_inputs, monkeypatch, tmp_path):
    """Drive actual OS stdin/stdout pipes while keeping acquisition synthetic."""
    if os.name != 'posix':
        pytest.skip('Private confirmation pipes are a POSIX installer boundary.')
    import threading
    import sys
    tmp_path.chmod(0o700)
    acquired, requests = [], []
    recipe = {'version': '1.2.3', 'revision': 'a' * 40, 'target': 'windows-x86_64', 'sequence': 3}
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda chosen: {
        'channel': chosen, 'recipe': recipe, 'artifact': {'url': 'unused'}})
    def prepare(selection, folder):
        acquired.append(selection['recipe'])
        return tmp_path, {'python': str(tmp_path / 'python'), 'directory': str(tmp_path)}
    monkeypatch.setattr(consumer_online, '_prepare', prepare)
    def backend(python, value, request_path):
        requests.append(dict(value))
        if value['action'] == 'install':
            assert value['selection'] == {'schemaVersion': 1, 'identity': 'a' * 64}
            assert value['confirmation']['schemaVersion'] == 1
            return {'schemaVersion': 1, 'ok': True, 'status': 'installed'}
        return offered(value)
    monkeypatch.setattr(consumer_online, '_backend', backend)

    def exchange(decisions, *, saved_result=True):
        result_parent = tmp_path / 'pipe-results'
        result_parent.mkdir(mode=0o700)
        result_path = result_parent / 'pipe-result.json'
        choice_read, choice_write = os.pipe()
        frame_read, frame_write = os.pipe()
        frames, peer_errors = [], []
        def peer():
            try:
                with os.fdopen(frame_read, 'rb') as incoming, os.fdopen(choice_write, 'wb', buffering=0) as outgoing:
                    for line in incoming:
                        frame = json.loads(line)
                        frames.append(frame)
                        if frame['event'] == 'plan':
                            decision = decisions(frame, frames)
                            if decision is None:
                                outgoing.close()
                            else:
                                outgoing.write(decision if isinstance(decision, bytes) else
                                               (json.dumps(decision) + '\n').encode())
            except BaseException as error:
                peer_errors.append(error)
        thread = threading.Thread(target=peer, daemon=True)
        thread.start()
        original_in, original_out = sys.stdin, sys.stdout
        try:
            with os.fdopen(choice_read, 'r', encoding='utf-8') as incoming, os.fdopen(frame_write, 'w', encoding='utf-8') as outgoing:
                sys.stdin, sys.stdout = incoming, outgoing
                code = consumer_online.main(['--confirm-pipe', '--destination', str(tmp_path / 'installed'),
                                             '--result-file', str(result_path)])
        finally:
            sys.stdin, sys.stdout = original_in, original_out
        thread.join(5)
        assert not thread.is_alive() and not peer_errors
        result = json.loads(result_path.read_bytes()) if saved_result else frames[-1]['result']
        assert frames[-1] == {'schemaVersion': 1, 'event': 'result', 'result': result}
        return code, frames, result, requests, acquired
    return exchange


def answer(frame, decision='confirm', **extra):
    return {'schemaVersion': 1, 'token': frame['token'], 'decision': decision, **extra}


def test_private_pipe_reuses_matching_recipe_after_channel_choice_and_installs_once(pipe_exchange):
    def choose(frame, frames):
        return answer(frame, 'choose-channel', channel='preview') if len(frames) == 1 else answer(frame)
    code, frames, result, requests, acquired = pipe_exchange(choose)
    assert code == 0 and result['channel'] == 'preview'
    assert len(acquired) == 1
    assert [request['action'] for request in requests] == ['discover', 'plan', 'plan', 'install']
    assert [frame['channel'] for frame in frames[:-1]] == ['recommended', 'preview']
    assert frames[0]['token'] != frames[1]['token']


@pytest.mark.parametrize('eof', [False, True])
def test_private_pipe_cancel_and_eof_are_completed_no_effect_outcomes(pipe_exchange, eof):
    code, _, result, requests, _ = pipe_exchange(lambda frame, _: None if eof else answer(frame, 'cancel'))
    assert code == 2 and result['ok'] is True and result['status'] == 'cancelled'
    assert result['operation'] is None
    assert [request['action'] for request in requests] == ['discover', 'plan']


@pytest.mark.parametrize('invalid', ['oversize', 'wrong-token', 'extra-key', 'wrong-type', 'partial', 'object-decision'])
def test_private_pipe_rejects_ambiguous_input_without_installing(pipe_exchange, invalid):
    def choice(frame, _):
        if invalid == 'oversize':
            return b'x' * 4097 + b'\n'
        if invalid == 'partial':
            return b'{}' + b'x' * 4095
        result = answer(frame)
        if invalid == 'wrong-token':
            result['token'] = '0' * 32
        elif invalid == 'extra-key':
            result['yes'] = True
        elif invalid == 'object-decision':
            result['decision'] = {'confirm': True}
        else:
            result['schemaVersion'] = True
        return result
    code, _, result, requests, _ = pipe_exchange(choice)
    assert code == 1 and result['status'] == 'failed'
    assert not any(request['action'] == 'install' for request in requests)


def test_old_plan_token_cannot_confirm_changed_channel(pipe_exchange):
    def choice(frame, frames):
        return (answer(frame, 'choose-channel', channel='preview') if len(frames) == 1 else
                answer(frames[0]))
    code, _, result, requests, _ = pipe_exchange(choice)
    assert code == 1 and result['failurePhase'] == 'confirm'
    assert not any(request['action'] == 'install' for request in requests)


def test_backend_plan_capability_is_a_pre_effect_cli_fence(monkeypatch, tmp_path):
    commands = []
    def old_backend(command, **kwargs):
        commands.append(command)
        assert '--confirm-plan' in command
        return subprocess.CompletedProcess(command, 2, '', 'unrecognized arguments: --confirm-plan')
    monkeypatch.setattr(consumer_online.subprocess, 'run', old_backend)
    with pytest.raises(RuntimeError, match='saved operation'):
        consumer_online._backend(tmp_path / 'python', {'schemaVersion': 1, 'action': 'install',
            'confirmPlan': True}, tmp_path / 'request.json')
    assert len(commands) == 1


def test_pipe_refuses_existing_result_before_any_acquisition(bootstrap_inputs, monkeypatch, tmp_path):
    import io
    monkeypatch.setattr(consumer_online.sys, 'stdin', io.TextIOWrapper(io.BytesIO(b'')))
    monkeypatch.setattr(consumer_online.sys, 'stdout', io.StringIO())
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda *a: pytest.fail('must not acquire'))
    result = tmp_path / 'prior.json'
    result.write_text('original saved result')
    assert consumer_online.main(['--confirm-pipe', '--result-file', str(result)]) == 1
    assert result.read_text() == 'original saved result'


def test_private_pipe_is_not_a_windows_acl_claim(bootstrap_inputs, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(consumer_online.sys, 'platform', 'win32')
    monkeypatch.setattr(consumer_online.channels, 'resolve', lambda *a: pytest.fail('must not acquire'))
    result = tmp_path / 'windows-result.json'
    assert consumer_online.main(['--confirm-pipe', '--result-file', str(result)]) == 1
    assert not result.exists()
    frame = json.loads(capsys.readouterr().out)
    assert frame['result']['failurePhase'] == 'validate'
    assert 'Mac and Linux' in frame['result']['message']


@pytest.mark.parametrize('replacement', ['directory', 'link', 'permissions'])
def test_private_result_parent_change_during_choice_has_no_install(pipe_exchange, tmp_path, replacement):
    def choice(frame, _):
        parent = tmp_path / 'pipe-results'
        if replacement == 'permissions':
            parent.chmod(0o755)
        else:
            parent.rename(tmp_path / 'original-results')
            if replacement == 'directory':
                parent.mkdir(mode=0o700)
            else:
                parent.symlink_to(tmp_path / 'original-results', target_is_directory=True)
        return answer(frame)
    code, _, result, requests, _ = pipe_exchange(choice, saved_result=False)
    assert code == 1 and result['failurePhase'] == 'confirm'
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert not (tmp_path / 'pipe-results' / 'pipe-result.json').exists()
    assert not any(request['action'] == 'install' for request in requests)


def test_private_result_parent_change_after_install_keeps_actual_outcome(pipe_exchange, monkeypatch, tmp_path):
    original = consumer_online._backend
    def backend(python, request, path):
        result = original(python, request, path)
        if request['action'] == 'install':
            parent = tmp_path / 'pipe-results'
            parent.rename(tmp_path / 'original-results')
            parent.mkdir(mode=0o700)
        return result
    monkeypatch.setattr(consumer_online, '_backend', backend)
    code, _, result, requests, _ = pipe_exchange(lambda frame, _: answer(frame), saved_result=False)
    assert code == 1 and result['ok'] is True and result['status'] == 'installed'
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert not (tmp_path / 'pipe-results' / 'pipe-result.json').exists()
    assert [request['action'] for request in requests].count('install') == 1


def test_private_result_write_uses_held_parent_if_name_changes_after_check(pipe_exchange, monkeypatch, tmp_path):
    original = consumer_online._write_new
    def changed(path, value, *, directory=None):
        if directory is not None:
            parent = tmp_path / 'pipe-results'
            parent.rename(tmp_path / 'original-results')
            parent.mkdir(mode=0o700)
        original(path, value, directory=directory)
    monkeypatch.setattr(consumer_online, '_write_new', changed)
    code, _, result, requests, _ = pipe_exchange(lambda frame, _: answer(frame), saved_result=False)
    assert code == 1 and result['ok'] is True and result['status'] == 'installed'
    assert result['resultFileError']['failurePhase'] == 'result-write'
    assert not (tmp_path / 'pipe-results' / 'pipe-result.json').exists()
    saved = json.loads((tmp_path / 'original-results' / 'pipe-result.json').read_bytes())
    assert saved['ok'] is True and saved['status'] == 'installed'
    assert [request['action'] for request in requests].count('install') == 1


@pytest.fixture
def canonical_selected(account, delivery, monkeypatch):
    import functools
    from amplifier_web import consumer_installation as installation, consumer_setup_discovery as discovery
    from test_consumer_updates import fake_runner, SOURCE, TARGET, VERSION
    root = account / 'new-parent' / 'Amplifier'
    runner, calls = fake_runner(delivery[2])
    monkeypatch.setattr(installation, 'prepare', functools.partial(installation.prepare, run=runner))
    request = {'schemaVersion': 1, 'action': 'prepare', 'archive': str(delivery[0]),
               'destination': str(root), 'delivery': delivery[1], 'revision': SOURCE,
               'version': VERSION, 'target': TARGET, 'selection': discovery.discover(root)['selection'],
               'startup': False}
    return root, request, calls


def planned_install(value, plan):
    return {**value, 'action': 'install', 'yes': True, 'selection': plan.get('selection'),
            'confirmation': plan['confirmation']}


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-discovery backend')
async def test_bound_backend_keeps_original_fresh_selection_and_stopped_intent(canonical_selected):
    root, request, calls = canonical_selected
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'preview', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    assert plan['plan'] == {'action': 'install', 'channel': 'preview', 'version': request['version'],
        'installedVersion': None, 'canConfirm': True, 'message': 'Install Amplifier and keep your chats and settings.'}
    assert not root.exists() and calls == []
    result = await consumer_online_setup.run(planned_install(value, plan))
    assert result['status'] == 'installed' and result['service']['requested'] is False
    assert len(calls) == 2


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-discovery backend')
@pytest.mark.parametrize('race', ['service', 'manager', 'parent', 'root', 'file', 'lock-link', 'lock-replaced'])
async def test_bound_fresh_reservation_rechecks_canonical_identity_inside_lock(canonical_selected, monkeypatch, race):
    from contextlib import contextmanager
    from amplifier_web import consumer_setup_discovery as discovery, deployment_service as services
    root, request, calls = canonical_selected
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'recommended', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    original = operations.FileLock
    @contextmanager
    def changed(*args, **kwargs):
        with original(*args, **kwargs) as held:
            if race == 'service':
                path = services.unit_path()
                path.parent.mkdir(parents=True, mode=0o700)
                path.write_text('new service; must not be used')
                path.chmod(0o600)
            elif race == 'manager':
                monkeypatch.setattr(discovery, '_manager', lambda _: 'running')
            elif race in {'parent', 'root'}:
                path = root if race == 'root' else Path.home()
                saved = path.with_name(path.name + '-original')
                path.rename(saved)
                path.mkdir(mode=0o700)
                if race == 'parent':
                    root.mkdir(parents=True, mode=0o700)
                (root / '.consumer-setup-operation.lock').touch(mode=0o600)
            elif race == 'file':
                (root / 'foreign').write_text('keep this')
            elif race == 'lock-link':
                lock = root / '.consumer-setup-operation.lock'
                lock.rename(root / 'original-lock')
                lock.symlink_to(root / 'original-lock')
            else:
                lock = root / '.consumer-setup-operation.lock'
                lock.unlink()
                lock.touch(mode=0o600)
            yield held
    monkeypatch.setattr(operations, 'FileLock', changed)
    with pytest.raises(ValueError, match='changed|appeared|Another service'):
        await consumer_online_setup.run(planned_install(value, plan))
    assert calls == []
    assert not (root / operations.RECORD).exists() and not (root / 'bootstrap').exists()
    if race == 'file':
        assert (root / 'foreign').read_text() == 'keep this'
    if race == 'service':
        assert services.unit_path().read_text() == 'new service; must not be used'


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-discovery backend')
async def test_bound_backend_refuses_new_original_target_without_preparing(selected, monkeypatch):
    from amplifier_web import consumer_setup_discovery as discovery
    root, request, calls = selected
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'recommended', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    original = discovery.discover(root)
    monkeypatch.setattr(discovery, 'discover', lambda _: {**original, 'selection': {'schemaVersion': 1, 'identity': 'c' * 64}})
    with pytest.raises(ValueError, match='installation or setup choice changed'):
        await consumer_online_setup.run(planned_install(value, plan))
    assert not root.exists() and calls == []


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-operation backend')
async def test_bound_prepared_continuation_uses_same_saved_operation(selected):
    root, request, calls = selected
    prepared = await operations.prepare({**request, 'releaseChannel': 'preview'})
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'preview', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    assert plan['plan']['canConfirm'] and plan['operation'] == prepared['operation']
    result = await consumer_online_setup.run(planned_install(value, plan))
    assert result['status'] == 'installed' and result['operation'] == prepared['operation']
    assert len(calls) == 2


@pytest.mark.skipif(os.name == 'nt', reason='POSIX original-operation backend')
async def test_prepared_operation_change_inside_lock_prevents_activation(selected, monkeypatch):
    from contextlib import contextmanager
    root, request, calls = selected
    prepared = await operations.prepare({**request, 'releaseChannel': 'preview'})
    value = {**request, 'action': 'plan', 'confirmPlan': True, 'channel': 'preview', 'noOpen': True}
    plan = await consumer_online_setup.run(value)
    original_lock = operations.FileLock
    @contextmanager
    def changed(*args, **kwargs):
        with original_lock(*args, **kwargs):
            saved = operations.read(root / operations.RECORD)
            operations._save(root, {**saved, 'phase': 'unknown', 'message': 'another uncertain action'})
            yield
    monkeypatch.setattr(operations, 'FileLock', changed)
    with pytest.raises(ValueError, match='saved setup operation or update channel changed'):
        await consumer_online_setup.run(planned_install(value, plan))
    assert operations.read(root / operations.RECORD)['phase'] == 'unknown'
    assert len(calls) == 2


@pytest.mark.parametrize('mode', [1, 'true', None])
async def test_backend_refuses_nonboolean_plan_mode_before_discovery(monkeypatch, mode):
    monkeypatch.setattr(operations, 'discover', AsyncMock(side_effect=AssertionError('no discovery')))
    with pytest.raises(ValueError, match='confirmation mode'):
        await consumer_online_setup.run({'schemaVersion': 1, 'action': 'install', 'confirmPlan': mode})


def test_changed_saved_channel_during_acquisition_is_not_silently_substituted(bootstrap_inputs, monkeypatch, tmp_path):
    requests = []
    def backend(python, value, path):
        requests.append(value['action'])
        return offered(value, channel='recommended' if value['action'] == 'discover' else 'experimental')
    monkeypatch.setattr(consumer_online, '_backend', backend)
    assert consumer_online.main(bootstrap_inputs) == 1
    result = json.loads((tmp_path / 'result.json').read_bytes())
    assert result['status'] == 'failed' and 'saved update channel changed' in result['message']
    assert requests == ['discover', 'plan']


def test_pipe_acquires_each_changed_recipe_only_once(pipe_exchange, monkeypatch):
    original = consumer_online.channels.resolve
    def resolve(channel):
        selected = original(channel)
        return {**selected, 'recipe': {**selected['recipe'], 'version': '1.2.4', 'sequence': 4}} if channel == 'preview' else selected
    monkeypatch.setattr(consumer_online.channels, 'resolve', resolve)
    def choose(frame, frames):
        if len(frames) <= 2:
            return answer(frame, 'choose-channel', channel='preview' if len(frames) == 1 else 'recommended')
        return answer(frame)
    code, frames, result, requests, acquired = pipe_exchange(choose)
    assert code == 0 and result['channel'] == 'recommended'
    assert [entry['version'] for entry in acquired] == ['1.2.3', '1.2.4']
    assert [frame['version'] for frame in frames[:-1]] == ['1.2.3', '1.2.4', '1.2.3']
    assert sum(request['action'] == 'install' for request in requests) == 1


@pytest.mark.parametrize('change', ['extra-field', 'wrong-version', 'wrong-channel', 'nonboolean',
                                  'unavailable-action', 'object-action'])
def test_bootstrap_refuses_misbound_or_open_plan_shape(bootstrap_inputs, monkeypatch, change):
    requests = []
    def backend(python, request, path):
        requests.append(request['action'])
        result = offered(request)
        if request['action'] == 'plan':
            if change == 'extra-field':
                result['plan']['token'] = 'forged'
            elif change == 'wrong-version':
                result['plan']['version'] = '99.0.0'
            elif change == 'wrong-channel':
                result['plan']['channel'] = 'experimental'
            elif change == 'nonboolean':
                result['plan']['canConfirm'] = 1
            elif change == 'object-action':
                result['plan']['action'] = {'install': True}
            else:
                result['plan']['action'] = None
        return result
    monkeypatch.setattr(consumer_online, '_backend', backend)
    assert consumer_online.main(bootstrap_inputs) == 1
    assert requests == ['discover', 'plan']
