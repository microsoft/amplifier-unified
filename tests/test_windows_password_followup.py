"""Ten bounded review follow-ups; synthetic settings and credentials only."""
import ctypes
import getpass
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from amplifier_web import auth, browser_entry as entry, cli, deployment
from test_browser_code import (LOCAL, REMOTE, PASSWORD, call, files, home, host,
                               local_ticket, open_ticket, owner_page, signed_in, with_key)
from test_windows_password import password_command


def test_default_username_help_does_not_show_the_name(host, monkeypatch):
    monkeypatch.setattr(entry, '_windows_account_name', lambda: 'Private owner name')
    entry.set_password(host['service'].data_dir, PASSWORD)
    for at in (LOCAL, REMOTE):
        page = call(host, '/login', method='GET', at=at).text
        assert ('If you set no username, it is the name of the Windows account that runs Amplifier on the PC.' in page)
        assert 'Private owner name' not in page
        assert 'autocomplete="username"' in page


def test_typed_and_saved_names_strip_spaces(host, password_command, home, monkeypatch, capsys):
    entry.save_sign_in_settings(home, username='  Brian  ')
    assert deployment.load_server_config(home)['sign_in_username'] == 'Brian'
    entry.set_password(home, PASSWORD)
    for at in (LOCAL, REMOTE):
        assert signed_in(with_key(host, PASSWORD, username='  bRIAN  ', at=at))
    assert host['browser_key'].failures == 0
    monkeypatch.setattr(getpass, 'getpass', lambda prompt: PASSWORD)
    password_command('--username', '  Chosen name  ')
    assert deployment.load_server_config(home)['sign_in_username'] == 'Chosen name'
    assert 'Username: Chosen name\n' in capsys.readouterr().out
    result, _ = owner_page(host, method='POST', form={
        'action': 'set', 'username': '  Owner page name  ', 'password': PASSWORD, 'confirm': PASSWORD})
    assert result.status == 303
    assert deployment.load_server_config(home)['sign_in_username'] == 'Owner page name'
    page, _ = owner_page(host)
    assert 'value="Owner page name"' in page.text


@pytest.mark.parametrize('username', ['', '   ', 'bad\tname', '\tname', 'x' * 257])
def test_command_invalid_username_changes_nothing_before_password_prompt(password_command, home, monkeypatch, username):
    entry.set_password(home, PASSWORD)
    before = {path: path.read_bytes() for path in home.rglob('*') if path.is_file()}
    monkeypatch.setattr(getpass, 'getpass', lambda prompt: pytest.fail('Asked for a password'))
    monkeypatch.setattr(entry, 'set_password', lambda *args: pytest.fail('Saved a password'))
    with pytest.raises(SystemExit) as stopped:
        password_command('--username', username)
    assert str(stopped.value) == ('Use a username of 1 to 256 characters. Do not use control characters. '
                                  'Nothing was changed.')
    assert before == {path: path.read_bytes() for path in home.rglob('*') if path.is_file()}


def test_owner_page_password_session_has_a_true_way_back(host):
    entry.set_password(host['service'].data_dir, PASSWORD)
    cookie = with_key(host, PASSWORD, at=LOCAL).cookies[auth.SESSION_COOKIE].value
    for at in (LOCAL, REMOTE):
        page, _ = owner_page(host, session=cookie, at=at)
        assert page.status == 403 and '<form' not in page.text
        assert ('This browser signed in with the password or a key, so it cannot change the password. '
                'On the PC that runs Amplifier, run this in a terminal: amplifier open. '
                'Then open this page again. Or run: amplifier browsers password.') in page.text
    # A browser without a valid session is not told that it used a password.
    page, _ = owner_page(host, session='invalid')
    assert 'This browser signed in with the password' not in page.text


def test_owner_page_other_device_needs_both_fields(host):
    page, _ = owner_page(host)
    assert ('On the other device, open one of these addresses and type your Amplifier username and password:'
            in page.text)
    assert 'and type the password:' not in page.text


@pytest.mark.parametrize('error', [OSError('synthetic read error'), ValueError('bad setting'),
                                   yaml.YAMLError('bad YAML'), RuntimeError('unexpected settings error')])
def test_settings_read_errors_do_not_spend_ticket_without_cookie_or_count_password(host, monkeypatch, error):
    # Issue before the settings fault, as a running host does.
    ticket = local_ticket(host)
    def unreadable(*args, **kwargs):
        raise error
    monkeypatch.setattr(deployment, 'load_server_config', unreadable)
    result = open_ticket(host, ticket)
    assert signed_in(result)
    assert not auth.session_is_remote(result.cookies[auth.SESSION_COOKIE].value)
    assert result.headers['Cache-Control'] == 'no-store'
    assert open_ticket(host, ticket).status == 403
    entry.set_password(host['service'].data_dir, PASSWORD)
    for at in (LOCAL, REMOTE):
        result = with_key(host, PASSWORD, username='owner', at=at)
        assert result.status == 303 and result.headers['Location'] == '/login?error=wait'
        assert auth.SESSION_COOKIE not in result.cookies
        assert host['browser_key'].failures == 0 and host['browser_key'].wait() == 0
        page = call(host, '/login?error=wait', method='GET', at=at)
        assert page.status == 200 and 'The password was not checked. Type it again.' in page.text
        assert 'synthetic read error' not in page.text and 'bad YAML' not in page.text


def test_malformed_yaml_keeps_launcher_and_does_not_count_a_password(host):
    root = host['service'].data_dir
    entry.set_password(root, PASSWORD)
    ticket = local_ticket(host)
    deployment.write_private(deployment.config_path(root), 'bind: [\n', owned_root=root)
    assert signed_in(open_ticket(host, ticket))
    result = with_key(host, PASSWORD, username='name', at=LOCAL)
    assert result.status == 303 and result.headers['Location'] == '/login?error=wait'
    assert host['browser_key'].failures == 0
    page = call(host, '/login?error=wait', method='GET')
    assert page.status == 200 and 'The password was not checked. Type it again.' in page.text


def test_windows_default_name_uses_the_windows_api_not_shell_environment(host, monkeypatch, password_command, capsys):
    root = host['service'].data_dir
    for name in ('LOGNAME', 'USER', 'LNAME', 'USERNAME'):
        monkeypatch.setenv(name, 'Wrong shell name')
    def api_name(buffer, size):
        assert size._obj.value == 257
        buffer.value = 'Windows owner'
        return 1
    api = Mock(side_effect=api_name)
    monkeypatch.setattr(ctypes, 'WinDLL', lambda *args, **kwargs: SimpleNamespace(GetUserNameW=api), raising=False)
    monkeypatch.setattr(getpass, 'getuser', lambda: pytest.fail('Used the environment instead of Windows'))
    assert entry.sign_in_username(root) == 'Windows owner'
    assert api.argtypes[0] == ctypes.c_wchar_p
    entry.set_password(root, PASSWORD)
    assert signed_in(with_key(host, PASSWORD, username='windows OWNER', at=LOCAL))
    assert not signed_in(with_key(host, PASSWORD, username='Wrong shell name', at=LOCAL))
    assert 'value="Windows owner"' in owner_page(host)[0].text
    entry.remove_key(root)
    entry.save_sign_in_settings(root, dismissed=False)
    first = open_ticket(host, local_ticket(host))
    assert first.headers['Location'] == entry.PASSWORD_PATH + '?first=1'
    assert 'value="Windows owner"' in owner_page(host, query='?first=1')[0].text
    monkeypatch.setattr(getpass, 'getpass', lambda prompt: PASSWORD)
    password_command()
    assert 'Username: Windows owner\n' in capsys.readouterr().out
    assert deployment.load_server_config(root)['sign_in_username'] == 'Windows owner'


def test_default_name_fallback_and_no_name_are_safe(host, monkeypatch, password_command, capsys):
    root = host['service'].data_dir
    def missing():
        raise OSError('No account name')
    monkeypatch.setattr(entry, '_windows_account_name', missing)
    monkeypatch.setattr(getpass, 'getuser', lambda: ' Fallback name ')
    assert entry.sign_in_username(root) == 'Fallback name'
    monkeypatch.setattr(getpass, 'getuser', missing)
    assert entry.sign_in_username(root) == ''
    entry.set_password(root, PASSWORD)
    for at in (LOCAL, REMOTE):
        page = call(host, '/login', method='GET', at=at)
        assert page.status == 200 and '<input id="username"' not in page.text
        assert ('No Amplifier username is set. On the PC that runs Amplifier, open a new terminal window and run: '
                'amplifier browsers password --username NAME.') in page.text
        assert not signed_in(with_key(host, PASSWORD, username='anything', at=at))
        assert host['browser_key'].failures == 0
    assert 'value="" maxlength="256" required' in owner_page(host)[0].text
    entry.remove_key(root)
    entry.save_sign_in_settings(root, dismissed=False)
    first = open_ticket(host, local_ticket(host))
    assert first.headers['Location'] == entry.PASSWORD_PATH + '?first=1'
    assert 'value="" maxlength="256" required' in owner_page(
        host, query='?first=1', session=first.cookies[auth.SESSION_COOKIE].value)[0].text
    monkeypatch.setattr(getpass, 'getpass', lambda prompt: pytest.fail('Password was asked for without a name'))
    with pytest.raises(SystemExit) as stopped:
        password_command()
    assert str(stopped.value) == ('No Amplifier username is set. Run: '
                                  'amplifier browsers password --username NAME. Nothing was changed.')
    capsys.readouterr()
    # An explicitly chosen name does not depend on either default-name reader.
    monkeypatch.setattr(getpass, 'getpass', lambda prompt: PASSWORD)
    password_command('--username', 'Chosen owner')
    assert entry.sign_in_username(root) == 'Chosen owner'
    assert signed_in(with_key(host, PASSWORD, username='Chosen owner', at=LOCAL))


def test_local_launcher_words_with_and_without_start_menu(host, monkeypatch):
    page = call(host, '/login', method='GET').text
    assert ('On the Windows PC that runs Amplifier, open a new terminal window and run: amplifier open. '
            'This opens Amplifier without typing a password.') in page
    assert 'command-line install' not in page and "install's data folder" not in page
    monkeypatch.setattr(entry, '_start_menu_opens', lambda app: True)
    page = call(host, '/login', method='GET').text
    assert ('Open Amplifier from the Start menu: Amplifier. Amplifier then opens in your browser. '
            'This opens Amplifier without typing a password.') in page


def test_no_password_words_match_the_local_launcher_path(host):
    for at in (LOCAL, REMOTE):
        page = call(host, '/login', method='GET', at=at).text
        assert ('No Amplifier password is set. On the PC that runs Amplifier, open '
                'Settings \u2192 Computers &amp; connections \u2192 Sign-in from other devices \u2192 '
                'Set or change the password to set a username and password. '
                'Or open a new terminal window there and run: '
                'amplifier browsers password.') in page
        assert 'type="password"' not in page


# Writer checks use synthetic settings. TLS gets an older caller snapshot;
# ordinary settings writers get a host whose live settings predate the saved name.
SIGN_IN = {'sign_in_username': 'Later owner', 'sign_in_setup_dismissed': True}


def check_sign_in(root):
    saved = deployment.load_server_config(root)
    assert {key: saved[key] for key in SIGN_IN} == SIGN_IN


def test_writer_browser_settings_keeps_the_other_sign_in_field(home):
    entry.save_sign_in_settings(home, username=SIGN_IN['sign_in_username'], dismissed=True)
    entry.save_sign_in_settings(home, dismissed=False)
    assert entry.sign_in_username(home) == SIGN_IN['sign_in_username']
    entry.save_sign_in_settings(home, username='Next owner')
    assert deployment.load_server_config(home)['sign_in_setup_dismissed'] is False


def test_writer_initial_config_creation_does_not_rewrite_saved_sign_in_fields(home):
    deployment.load_server_config(home)
    deployment.save_server_config(home, {**deployment.load_server_config(home), **SIGN_IN})
    before = deployment.config_path(home).read_bytes()
    check_sign_in(home)
    assert deployment.config_path(home).read_bytes() == before


def test_writer_cli_config_keeps_sign_in_fields(home):
    from argparse import Namespace
    deployment.save_server_config(home, {**deployment.load_server_config(home), **SIGN_IN})
    cli._config(Namespace(config_command='set', key='port', value='9412', more=[]), home)
    check_sign_in(home)
    cli._config(Namespace(config_command='reset', key='port'), home)
    check_sign_in(home)
    # A deliberate "reset all" is not an unrelated rewrite. Its existing meaning stays.
    cli._config(Namespace(config_command='reset', key='all'), home)
    reset = deployment.load_server_config(home)
    assert reset['sign_in_username'] is None and reset['sign_in_setup_dismissed'] is False


@pytest.mark.parametrize('renew', [False, True])
def test_writer_tls_keeps_later_sign_in_fields(tmp_path, monkeypatch, renew):
    from amplifier_web import tls
    monkeypatch.setattr(tls, '_WINDOWS', False)
    monkeypatch.setattr(deployment, '_WINDOWS', False)
    stale = deployment.load_server_config(tmp_path)
    if not renew:
        tls.setup_local_ca(tmp_path, stale)
    deployment.save_server_config(tmp_path, {**stale, **SIGN_IN})
    saved = tls.setup_local_ca(tmp_path, stale, force=renew)
    check_sign_in(tmp_path)
    assert {key: saved[key] for key in SIGN_IN} == SIGN_IN


@pytest.mark.parametrize('mode', ['setup-new', 'setup-reuse', 'setup-force', 'create-identity', 'keyless-force'])
def test_writer_windows_tls_keeps_later_sign_in_fields(tmp_path, monkeypatch, mode):
    from contextlib import contextmanager
    from amplifier_web import windows_tls as wt
    # Real TLS generation and save_server_config, portable private-file adapter.
    monkeypatch.setattr(deployment, '_WINDOWS', False)
    path = tmp_path / 'config/tls'
    path.mkdir(parents=True)
    @contextmanager
    def storage(root, *, create=False):
        class Pinned:
            def __init__(self):
                self.path = path
            def read_private(self, name, *, limit):
                value = (path / name).read_bytes()
                assert len(value) <= limit
                return value
            def publish_private(self, name, content, *, replace=False):
                with (path / name).open('wb' if replace else 'xb') as stream:
                    stream.write(content)
        yield Pinned()
    monkeypatch.setattr(wt, '_storage', storage)
    # Only the Windows file-hold adapter is replaced. TLS data and settings writes are real.
    @contextmanager
    def material(pinned, names):
        yield {name: pinned.read_private(name, limit=wt._LIMIT) for name in names}
    monkeypatch.setattr(wt, '_material', material)
    stale = deployment.load_server_config(tmp_path)
    if mode in {'setup-reuse', 'setup-force'}:
        wt.setup(tmp_path, stale)
    elif mode == 'keyless-force':
        wt.create_identity(tmp_path, stale)
    deployment.save_server_config(tmp_path, {**stale, **SIGN_IN})
    if mode == 'create-identity':
        assert wt.create_identity(tmp_path, stale) is not None
    else:
        result = wt.setup(tmp_path, stale, force=mode in {'setup-force', 'keyless-force'})
        assert {key: result[key] for key in SIGN_IN} == SIGN_IN
    check_sign_in(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize('writer', ['runtime-retention', 'external-agents'])
async def test_writer_running_host_keeps_sign_in_fields(tmp_path, writer):
    from amplifier_web.runtime import RuntimeManager
    from amplifier_web.service import AppService
    runtime = RuntimeManager()
    service = AppService(tmp_path / 'app', runtime, workspace=tmp_path)
    try:
        stale = deployment.load_server_config(service.data_dir)
        deployment.save_server_config(service.data_dir, {**stale, **SIGN_IN})
        if writer == 'runtime-retention':
            result = await service.dispatch('runtime.retention.update', {'patch': {'max_warm_workers': 41}})
            assert result['accepted']
            check_sign_in(service.data_dir)
        else:
            result = await service.dispatch('externalAgents.save', {'agent': {
                'id': 'synthetic', 'label': 'Synthetic agent', 'command': str(Path(__file__).absolute()), 'args': []}})
            assert result['accepted']
            check_sign_in(service.data_dir)
            saved = deployment.load_server_config(service.data_dir)['externalAgents'][0]
            from amplifier_web.external_agent_settings import revision
            result = await service.dispatch('externalAgents.remove', {'id': 'synthetic', 'expectedRevision': revision(saved)})
            assert result['accepted']
            check_sign_in(service.data_dir)
    finally:
        await service.close()
