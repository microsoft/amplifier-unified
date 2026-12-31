"""Outbound ntfy/Telegram delivery, quiet hours, redaction and private credentials.

All network traffic is replaced; no test contacts a real service.
"""
import asyncio
from datetime import datetime, timezone
import json
import logging
import traceback

import httpx
import pytest

from amplifier_web import notifications as module
from amplifier_web import settings_navigation as nav
from amplifier_web.host.config import _read_keys
from amplifier_web.management import Management
from amplifier_web.notifications import (
    GENERIC_MESSAGE,
    KEY_TELEGRAM_BOT_TOKEN,
    PREVIEW_SUMMARY_MAX_CHARS,
    SENT_LIMIT,
    Notifications,
    in_quiet_hours,
    redact_preview,
)
from amplifier_web.service import AppError, AppService

# Token-shaped fixtures are assembled at runtime so secret scanners never see a literal.
BOT = '123456789' + ':' + 'AAH' + 'fixtureTelegramSecretTokenValue_0123'
CHAT = '-1009876543210'
TOPIC = 'private-topic-fixture'
TOKEN = 'tk_private_ntfy_fixture'
SECRETS = (BOT, CHAT, TOPIC, TOKEN)
BOTH = {'enabled': True, 'topic': TOPIC, 'token': TOKEN,
        'telegramEnabled': True, 'telegramBotToken': BOT, 'telegramChatId': CHAT}
SESSION = {'title': 'Fixture chat'}


class Network:
    """Records posts; per-host outcomes are a status code or an exception."""

    def __init__(self):
        self.calls, self.outcomes, self.timeouts = [], {}, []

    def install(self, monkeypatch):
        network = self

        class Response:
            def __init__(self, status, *, is_telegram=False):
                self.status_code = status
                self._is_telegram = is_telegram

            def json(self):
                if self._is_telegram and self.status_code == 200:
                    return {'ok': True, 'result': {'message_id': 101}}
                return {'ok': False, 'description': f'raw {BOT} error'}

        class Client:
            def __init__(self, *, timeout=15.0, **kwargs):
                network.timeouts.append(timeout)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **options):
                network.calls.append({'url': url, **options})
                channel = 'telegram' if 'api.telegram.org' in url else 'ntfy'
                outcome = network.outcomes.get(channel, 200)
                if isinstance(outcome, str):
                    # Real client errors commonly carry the request URL.
                    raise httpx.ConnectError(f'{outcome}: {url} {options}')
                return Response(outcome, is_telegram=(channel == 'telegram'))

        monkeypatch.setattr(httpx, 'AsyncClient', Client)
        return self

    def telegram(self):
        return [call for call in self.calls if 'api.telegram.org' in call['url']]

    def ntfy(self):
        return [call for call in self.calls if 'api.telegram.org' not in call['url']]


@pytest.fixture(autouse=True)
def isolated_shared_home(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))


@pytest.fixture
def network(monkeypatch):
    return Network().install(monkeypatch)


def configured(tmp_path, **patch):
    owner = Notifications(tmp_path)
    owner.save({**BOTH, **patch})
    return owner


def generation(identity='one', text='Finished the report.'):
    return {'generation_id': identity, 'text': text}


def assert_no_secrets(value):
    text = value if isinstance(value, str) else json.dumps(value)
    for secret in SECRETS:
        assert secret not in text


async def test_telegram_request_is_an_exact_bounded_outbound_post(tmp_path, network):
    owner = configured(tmp_path, enabled=False, preview=True)
    await owner.send(SESSION, generation(text='x' * 5000))
    [call] = network.calls
    assert call['url'] == f'https://api.telegram.org/bot{BOT}/sendMessage'
    assert set(call['json']) == {'chat_id', 'text', 'disable_web_page_preview', 'disable_notification'}
    assert call['json']['chat_id'] == CHAT
    assert call['json']['disable_web_page_preview'] is True
    assert call['json']['disable_notification'] is False
    assert call['json']['text'].startswith('Fixture chat\n\nxxx')
    _, body = call['json']['text'].split('\n\n', 1)
    assert len(body) == PREVIEW_SUMMARY_MAX_CHARS
    assert body.endswith('…')
    assert len(call['json']['text']) <= 1000
    assert call['follow_redirects'] is False
    assert network.timeouts == [15.0]


async def test_ntfy_request_keeps_its_existing_shape(tmp_path, network):
    owner = configured(tmp_path, telegramEnabled=False, server='https://ntfy.example/')
    await owner.send(SESSION, generation())
    [call] = network.calls
    assert call['url'] == 'https://ntfy.example'
    assert call['headers'] == {'Authorization': 'Bearer ' + TOKEN}
    assert call['json'] == {'topic': TOPIC, 'title': 'Amplifier', 'message': GENERIC_MESSAGE}
    network.calls.clear()
    owner.save({'preview': True})
    await owner.send({'title': f'Fixture chat {TOKEN}'}, generation('two'))
    [call] = network.calls
    assert call['json'] == {'topic': TOPIC, 'title': 'Fixture chat [redacted]',
                            'message': 'Finished the report.'}


@pytest.mark.parametrize('outcome', ['connect failed', 401, 302])
async def test_delivery_errors_and_logs_never_carry_credentials(tmp_path, network, caplog, outcome):
    owner = configured(tmp_path, enabled=False)
    network.outcomes['telegram'] = outcome
    with caplog.at_level(logging.DEBUG), pytest.raises(RuntimeError) as caught:
        await owner.send(SESSION, generation())
    error = caught.value
    rendered = ''.join(traceback.format_exception(type(error), error, error.__traceback__))
    assert error.__context__ is None and error.__cause__ is None
    assert 'Telegram delivery failed' in str(error)
    for text in (str(error), repr(error), caplog.text):
        assert_no_secrets(text)
        assert 'api.telegram.org' not in text
    assert_no_secrets(rendered)
    result = await owner.test_delivery('telegram')
    assert result['channels']['telegram']['status'] == 'failed'
    assert_no_secrets(result)


async def test_all_channels_failing_raises_one_safe_aggregate(tmp_path, network):
    owner = configured(tmp_path)
    network.outcomes.update(ntfy='offline', telegram=500)
    with pytest.raises(RuntimeError) as caught:
        await owner.send(SESSION, generation())
    assert 'ntfy delivery failed' in str(caught.value)
    assert 'Telegram delivery failed' in str(caught.value)
    assert_no_secrets(str(caught.value))


@pytest.mark.parametrize('broken,working', [('ntfy', 'telegram'), ('telegram', 'ntfy')])
async def test_one_failed_channel_does_not_stop_the_other(tmp_path, network, caplog, broken, working):
    owner = configured(tmp_path)
    network.outcomes[broken] = 'offline'
    await owner.send(SESSION, generation())
    assert len(getattr(network, working)()) == 1
    assert 'delivery failed' in caplog.text
    assert_no_secrets(caplog.text)


async def test_each_generation_is_delivered_once_per_channel_and_tracking_is_bounded(tmp_path, network):
    owner = configured(tmp_path)
    await asyncio.gather(owner.send(SESSION, generation()), owner.send(SESSION, generation()))
    assert (len(network.ntfy()), len(network.telegram())) == (1, 1)
    network.calls.clear()
    owner.save({'enabled': False, 'telegramEnabled': False})
    for index in range(SENT_LIMIT):
        await owner.send(SESSION, generation(f'bulk-{index}'))
    assert len(owner._dedup) == SENT_LIMIT
    assert ('ntfy', 'completed', 'one') not in owner._dedup
    assert ('telegram', 'completed', f'bulk-{SENT_LIMIT - 1}') in owner._dedup
    # A response seen while a channel was off is not replayed once it is turned on.
    owner.save({'telegramEnabled': True})
    await owner.send(SESSION, generation(f'bulk-{SENT_LIMIT - 1}'))
    await owner.send(SESSION, {'text': 'no identity'})
    assert not network.calls


def test_public_and_errors_never_return_write_only_values(tmp_path):
    owner = configured(tmp_path)
    public = owner.public()
    assert not {'topic', 'token', 'telegramBotToken', 'telegramChatId'} & set(public)
    assert 'chatId' not in public['channels']['telegram']
    assert public['channels']['telegram']['chatIdConfigured'] is True
    assert all(public[key] is True for key in (
        'topicConfigured', 'tokenConfigured', 'telegramBotTokenConfigured', 'telegramChatIdConfigured'))
    assert_no_secrets(public)
    for patch in ({'telegramBotToken': BOT + '\n'}, {'telegramBotToken': BOT + ' x'},
                  {'telegramChatId': CHAT + ' '}, {'telegramChatId': ''}, {'topic': TOPIC + '/'},
                  {'token': 5}, {BOT: True}, {'quietHoursStart': BOT}):
        with pytest.raises(ValueError) as caught:
            owner.save(patch)
        assert_no_secrets(str(caught.value))
    assert owner.read()['telegramBotToken'] == BOT


@pytest.mark.parametrize('key,value', [
    ('telegramBotToken', 'abc:def'), ('telegramBotToken', '123456'), ('telegramBotToken', '1:a/b'),
    ('telegramChatId', 'abc'), ('telegramChatId', '@abc'), ('telegramChatId', '1' * 33),
    ('telegramChatId', 5), ('telegramEnabled', 'true'), ('quietHoursEnabled', 1),
])
def test_invalid_telegram_and_switch_values_are_rejected_without_writing(tmp_path, key, value):
    owner = Notifications(tmp_path)
    with pytest.raises(ValueError):
        owner.save({key: value})
    assert not owner.path.exists()


@pytest.mark.parametrize('patch', [
    {'telegramEnabled': True},
    {'telegramEnabled': True, 'telegramBotToken': BOT},
    {'telegramEnabled': True, 'telegramChatId': '@public_channel'},
])
def test_enabling_telegram_requires_both_values(tmp_path, patch):
    owner = Notifications(tmp_path)
    with pytest.raises(ValueError, match='bot token and chat ID'):
        owner.save(patch)
    assert not owner.path.exists()


def test_unrelated_saves_keep_credentials_and_empty_text_clears_a_turned_off_channel(tmp_path):
    owner = configured(tmp_path)
    owner.save({'quietHoursEnabled': True, 'preview': True, 'needsInput': True})
    assert [owner.read()[key] for key in ('topic', 'token', 'telegramBotToken', 'telegramChatId')] == [
        TOPIC, TOKEN, BOT, CHAT]
    with pytest.raises(ValueError):
        owner.save({'telegramBotToken': ''})
    with pytest.raises(ValueError):
        owner.save({'topic': ''})
    public = owner.save({'telegramEnabled': False, 'telegramBotToken': '', 'telegramChatId': '',
                         'enabled': False, 'topic': '', 'token': ''})
    assert not any(public[key] for key in (
        'topicConfigured', 'tokenConfigured', 'telegramBotTokenConfigured', 'telegramChatIdConfigured'))
    assert BOT not in owner.path.read_text()


def at(clock, tz=None):
    hour, minute = map(int, clock.split(':'))
    return datetime(2026, 1, 15, hour, minute, tzinfo=tz)


@pytest.mark.parametrize('start,end,quiet,loud', [
    ('09:00', '17:00', ('09:00', '12:30', '16:59'), ('08:59', '17:00', '23:00', '00:00')),
    ('22:00', '07:00', ('22:00', '23:59', '00:00', '06:59'), ('07:00', '12:00', '21:59')),
])
def test_daytime_and_overnight_quiet_hours(start, end, quiet, loud):
    value = {'quietHoursEnabled': True, 'quietHoursStart': start, 'quietHoursEnd': end}
    assert all(in_quiet_hours(value, at(clock)) for clock in quiet)
    assert not any(in_quiet_hours(value, at(clock)) for clock in loud)
    assert not in_quiet_hours({**value, 'quietHoursEnabled': False}, at(quiet[0]))


def test_quiet_hours_use_the_named_time_zone_and_host_local_time():
    value = {'quietHoursEnabled': True, 'quietHoursTimezone': 'America/Los_Angeles'}
    # 07:00 UTC is 23:00 the previous day in Los Angeles in January.
    assert in_quiet_hours(value, at('07:00', timezone.utc))
    assert not in_quiet_hours(value, at('20:00', timezone.utc))
    assert not in_quiet_hours({**value, 'quietHoursTimezone': 'Asia/Tokyo'}, at('07:00', timezone.utc))
    local = {'quietHoursEnabled': True}
    instant = at('07:00', timezone.utc)
    assert in_quiet_hours(local, instant) == in_quiet_hours(local, instant.astimezone().replace(tzinfo=None))
    assert isinstance(in_quiet_hours(local), bool)


@pytest.mark.parametrize('patch', [
    {'quietHoursStart': '24:00'}, {'quietHoursStart': '7:00'}, {'quietHoursEnd': '07:60'},
    {'quietHoursEnd': '07:00\n'}, {'quietHoursEnd': ''}, {'quietHoursStart': None},
    {'quietHoursTimezone': 'Mars/Olympus'}, {'quietHoursTimezone': '../etc/passwd'},
    {'quietHoursTimezone': '/etc/localtime'}, {'quietHoursTimezone': 'America'},
    {'quietHoursTimezone': 'A' * 5000},
    {'quietHoursEnabled': True, 'quietHoursStart': '08:00', 'quietHoursEnd': '08:00'},
])
def test_invalid_quiet_hours_are_rejected_without_writing(tmp_path, patch):
    owner = Notifications(tmp_path)
    with pytest.raises(ValueError):
        owner.save(patch)
    with pytest.raises(ValueError):
        owner.validate_delivery({**owner.read(), **patch})
    assert not owner.path.exists()


async def test_quiet_hours_suppress_pushes_but_an_explicit_test_still_sends(tmp_path, network, monkeypatch):
    class Night(datetime):
        current = datetime(2026, 1, 15, 23, 0)

        @classmethod
        def now(cls, tz=None):
            return cls.current.replace(tzinfo=tz)

    monkeypatch.setattr(module, 'datetime', Night)
    owner = configured(tmp_path, quietHoursEnabled=True)
    await owner.send(SESSION, generation('night'))
    assert not network.calls
    result = await owner.test_delivery()
    assert result['quietHoursActive'] is True
    assert [row['status'] for row in result['channels'].values()] == ['sent', 'sent']
    assert len(network.calls) == 2
    network.calls.clear()
    Night.current = datetime(2026, 1, 15, 12, 0)
    await owner.send(SESSION, generation('night'))  # Suppressed pushes are not replayed.
    assert not network.calls
    await owner.send(SESSION, generation('day'))
    assert len(network.calls) == 2
    assert (await owner.test_delivery())['quietHoursActive'] is False


async def test_test_delivery_reports_channel_selection_without_secrets(tmp_path, network):
    owner = Notifications(tmp_path)
    empty = await owner.test_delivery()
    assert {row['status'] for row in empty['channels'].values()} == {'skipped'}
    assert not network.calls
    owner.save({'topic': TOPIC, 'telegramBotToken': BOT, 'telegramChatId': CHAT})
    # "all" respects the switches; a named channel verifies before turning it on.
    assert {row['status'] for row in (await owner.test_delivery())['channels'].values()} == {'skipped'}
    assert not network.calls
    result = await owner.test_delivery('telegram')
    assert result['channels']['telegram'] == {
        'configured': True, 'enabled': False, 'status': 'sent',
        'detail': 'Test notification accepted for delivery.'}
    assert result['channels']['ntfy']['status'] == 'skipped'
    assert len(network.telegram()) == 1 and not network.ntfy()
    assert isinstance(result['testedAt'], float)
    assert not owner._dedup
    assert_no_secrets(result)
    with pytest.raises(ValueError):
        await owner.test_delivery('email')


SHORT_BOT = '12345' + ':' + 'shortSecretValue'
TINY_BOT = '1' + ':' + 'a'
UNSAVED_SHORT_BOT = '12345' + ':' + 'abc'

CREDENTIALS = [
    'Authorization: Bearer abc.DEF-123_456+/=',
    'bearer\nabcdefghijkl',
    'sk-' + 'abcdefghijklmnopqrstuvwx',
    'sk-' + 'ant-api03-abcdefgh_ijklmnop-qrstuvwx',
    'OPENAI_KEY=' + 'sk-' + 'proj-abcdefghijklmnop',
    *(f'gh{kind}_abcdefghijklmnopqrstuvwxyz012345' for kind in 'pousr'),
    'github_' + 'pat_' + '11ABCDEFG0abcdefghij_klmnopqrstuvwxyz',
    f'https://api.telegram.org/bot{SHORT_BOT}/sendMessage',
    '987654321' + ':' + 'AAH' + 'abcdefghijklmnopqrstuvwxyz012345',
]


def secret_part(text):
    for marker in ('sk-', 'ghp_', 'gho_', 'ghu_', 'ghs_', 'ghr_', 'github_pat_', '12345:', '987654321:'):
        if marker in text:
            return text[text.index(marker):].split('/')[0]
    return text.split()[-1]


@pytest.mark.parametrize('credential', CREDENTIALS)
async def test_preview_redacts_credentials_on_every_channel(tmp_path, network, credential):
    owner = configured(tmp_path, preview=True)
    await owner.send({'title': f'Fix {credential}'}, generation(text=f'before {credential} after'))
    assert len(network.calls) == 2
    for call in network.calls:
        body = json.dumps(call['json'])
        assert secret_part(credential) not in body
        assert '[redacted]' in body and 'before' in body and 'after' in body


@pytest.mark.parametrize('token', [SHORT_BOT, TINY_BOT, BOT])
@pytest.mark.parametrize('form', ['{}', 'https://api.telegram.org/bot{}/sendMessage'])
def test_redaction_removes_saved_secrets_of_any_length(token, form):
    redacted = redact_preview(f'before {form.format(token)} after', secrets=(token, '', None))
    assert redacted == f'before {form.format("[redacted]")} after'


def test_redaction_removes_the_longer_of_overlapping_secrets_whole():
    assert redact_preview('use abc123 or abc', secrets=('abc', 'abc123')) == (
        'use [redacted] or [redacted]')


def test_redaction_removes_an_unsaved_short_token_in_url_form():
    assert redact_preview(f'https://api.telegram.org/bot{UNSAVED_SHORT_BOT}/getMe') == (
        'https://api.telegram.org/bot[redacted]/getMe')


@pytest.mark.parametrize('form', ['{}', 'https://api.telegram.org/bot{}/sendMessage'])
@pytest.mark.parametrize('telegram_enabled', [True, False])
async def test_preview_redacts_short_saved_tokens(tmp_path, network, form, telegram_enabled):
    owner = configured(tmp_path, preview=True, telegramBotToken=SHORT_BOT, token='tk_9',
                       telegramEnabled=telegram_enabled)
    text = f'before {form.format(SHORT_BOT)} and tk_9 after'
    await owner.send({'title': text}, generation(text=text))
    assert len(network.calls) == 1 + telegram_enabled
    for call in network.calls:
        body = json.dumps(call['json'])
        assert 'shortSecretValue' not in body and 'tk_9' not in body
        assert f'before {form.format("[redacted]")} and [redacted] after' in (
            call['json'].get('message') or call['json']['text'])


def test_redaction_leaves_ordinary_text_alone():
    text = 'A task-force review of risk-based work at 12:30; see the bearer of news. Ratio 16:9.'
    assert redact_preview(text) == text


async def test_truncation_happens_after_redaction(tmp_path, network):
    owner = configured(tmp_path, preview=True)
    secret = 'sk-' + 'z' * 80
    await owner.send(SESSION, generation(text='a' * 990 + ' ' + secret))
    for call in network.calls:
        assert 'sk-' not in json.dumps(call['json'])
        assert len(call['json'].get('message', call['json'].get('text'))) <= 1000


async def test_preview_off_sends_only_the_generic_message(tmp_path, network):
    owner = configured(tmp_path)
    await owner.send(SESSION, generation(text='confidential response body'))
    [telegram], [ntfy] = network.telegram(), network.ntfy()
    assert telegram['json']['text'] == GENERIC_MESSAGE
    assert ntfy['json']['message'] == GENERIC_MESSAGE
    assert 'confidential' not in json.dumps([telegram['json'], ntfy['json']])


LEGACY = {'desktop': False, 'enabled': True, 'server': 'https://ntfy.sh', 'topic': TOPIC,
          'token': TOKEN, 'preview': False, 'completionBadge': True}


def legacy(tmp_path):
    owner = Notifications(tmp_path)
    owner.save({})
    owner.path.write_text(json.dumps(LEGACY))
    return owner


async def test_legacy_file_reads_with_defaults_without_being_rewritten(tmp_path, network):
    owner = legacy(tmp_path)
    before = owner.path.read_bytes()
    value = owner.read()
    assert value['telegramEnabled'] is False and value['quietHoursEnabled'] is False
    assert (value['quietHoursStart'], value['quietHoursEnd'], value['quietHoursTimezone']) == (
        '22:00', '07:00', '')
    public = owner.public()
    assert public['telegramBotTokenConfigured'] is False and public['needsInput'] is False
    assert not network.calls  # Migration never replays anything.
    await owner.send(SESSION, generation())
    assert len(network.ntfy()) == 1 and not network.telegram()
    assert owner.path.read_bytes() == before
    owner.save({'needsInput': True})
    saved = json.loads(owner.path.read_text())
    assert saved['schemaVersion'] == 2
    assert saved['channels']['telegram']['enabled'] is False
    assert_no_secrets(saved)
    assert owner.read()['topic'] == TOPIC and owner.read()['token'] == TOKEN


async def test_flat_3402_file_lifts_on_read_and_migrates_bot_token_to_keys_env_on_save(tmp_path, network):
    owner = Notifications(tmp_path)
    owner.path.parent.mkdir(parents=True, exist_ok=True)
    flat_3402 = {
        'desktop': True, 'preview': False, 'completionBadge': False,
        'enabled': True, 'server': 'https://ntfy.example', 'topic': TOPIC, 'token': TOKEN,
        'telegramEnabled': True, 'telegramBotToken': BOT, 'telegramChatId': CHAT,
        'quietHoursEnabled': True, 'quietHoursStart': '21:30', 'quietHoursEnd': '06:30',
        'quietHoursTimezone': 'America/Los_Angeles',
    }
    owner.path.write_text(json.dumps(flat_3402))
    before = owner.path.read_bytes()

    # Non-destructive lift into v2 on read/public without writing notifications.json or keys.env.
    value = owner.read()
    assert value['channels']['telegram']['enabled'] is True
    assert value['channels']['telegram']['chatId'] == CHAT
    assert value['telegramBotToken'] == BOT
    assert value['quietHours'] == {
        'enabled': True, 'start': '21:30', 'end': '06:30',
        'timezone': 'America/Los_Angeles', 'allowUrgent': True,
    }
    pub = owner.public()
    assert pub['telegramEnabled'] is True
    assert pub['telegramBotTokenConfigured'] is True
    assert pub['telegramChatIdConfigured'] is True
    assert pub['channels']['telegram']['botTokenConfigured'] is True
    assert pub['channels']['telegram']['chatIdConfigured'] is True
    assert 'chatId' not in pub['channels']['telegram']
    assert_no_secrets(pub)
    assert owner.path.read_bytes() == before
    assert not owner._keys_env_path().exists()

    # Saving any preference migrates telegramBotToken/topic/token into private keys.env
    # and strips all plaintext credentials from notifications.json while keeping chatId write-only in public().
    owner.save({'completionBadge': True})
    saved_json = json.loads(owner.path.read_text())
    assert saved_json['schemaVersion'] == 2
    assert saved_json['channels']['telegram']['enabled'] is True
    assert saved_json['channels']['telegram']['chatId'] == CHAT
    assert saved_json['quietHours']['timezone'] == 'America/Los_Angeles'
    for credential in (BOT, TOPIC, TOKEN):
        assert credential not in json.dumps(saved_json)
    assert_no_secrets(owner.public())
    assert _read_keys(owner._keys_env_path())[KEY_TELEGRAM_BOT_TOKEN] == BOT
    assert owner.read()['telegramBotToken'] == BOT


def test_reset_presentation_keeps_delivery_and_quiet_hours(tmp_path):
    owner = configured(tmp_path, preview=True, desktop=False, quietHoursEnabled=True,
                       quietHoursStart='20:00', quietHoursTimezone='Europe/Paris')
    before = owner.read()
    owner.reset_presentation(owner.reset_snapshot())
    after = owner.read()
    assert after['preview'] is False and after['previewMode'] == 'minimal' and after['desktop'] is True
    excluded = set(module.PRESENTATION_DEFAULTS) | {'previewMode'}
    assert {k: v for k, v in after.items() if k not in excluded} == {
        k: v for k, v in before.items() if k not in excluded}


def test_reset_presentation_accepts_a_legacy_file(tmp_path):
    owner = legacy(tmp_path)
    owner.reset_presentation(owner.reset_snapshot())
    assert owner.read()['topic'] == TOPIC and owner.read()['completionBadge'] is False


@pytest.mark.parametrize('seed', ['current', 'legacy'])
def test_clean_start_clears_every_delivery_setting(tmp_path, seed):
    owner = legacy(tmp_path) if seed == 'legacy' else configured(
        tmp_path, preview=True, quietHoursEnabled=True, quietHoursStart='20:00',
        quietHoursEnd='06:00', quietHoursTimezone='Europe/Paris', server='https://ntfy.example')
    public = owner.clean_start(owner.reset_snapshot())
    after = owner.read()
    for key, default in {**module.PRESENTATION_DEFAULTS, **module.DELIVERY_DEFAULTS}.items():
        assert after[key] == default
    assert after['schemaVersion'] == 2
    assert after['previewMode'] == 'minimal'
    assert after['channels']['telegram']['enabled'] is False
    assert after['channels']['telegram']['chatId'] is None
    assert_no_secrets(public)
    assert_no_secrets(owner.path.read_text())
    if owner._keys_env_path().exists():
        assert_no_secrets(owner._keys_env_path().read_text())


async def settle(app):
    for _ in range(100):
        tasks = list(app.tasks)
        if not tasks:
            return
        await asyncio.gather(*tasks)
    pytest.fail('App actions did not settle')


@pytest.fixture
async def app(tmp_path, monkeypatch):
    monkeypatch.setenv('AMPLIFIER_HOME', str(tmp_path / 'shared'))
    service = AppService(tmp_path / 'app', workspace=tmp_path)
    service.management = Management(service)
    try:
        yield service
    finally:
        await service.close()


async def test_agent_actions_configure_and_test_without_echoing_secrets(app, network):
    await app.dispatch('session.create', {'title': 'Caller'})
    session_id = app.state['selectedSessionId']

    async def agent(operation, args):
        return await app.app_bridge(operation, {'responseMode': 'receipt', **args}, session_id)

    names = {row['name'] for row in app.get_actions()}
    assert {'notifications.get', 'notifications.save', 'notifications.test'} <= names
    # Agents are fenced (403) from writing credentials or routing targets directly.
    with pytest.raises(AppError) as denied:
        await agent('dispatch', {'action': 'notifications.save', 'args': {'patch': BOTH}})
    assert denied.value.status == 403

    # Human UI session configures channels and credentials; agents can still save non-secret prefs & test.
    saved = await app.dispatch('notifications.save', {'patch': BOTH}, origin='ui')
    await settle(app)
    assert_no_secrets(saved)
    agent_pref = await agent('dispatch', {'action': 'notifications.save', 'args': {'patch': {'completionBadge': True}}})
    await settle(app)
    assert_no_secrets(agent_pref)
    get_receipt = await agent('dispatch', {'action': 'notifications.get', 'args': {}, 'id': 'get-check'})
    await settle(app)
    get_outcome = app.state['managementResults']['get-check']
    status_receipt = await agent('dispatch', {'action': 'notifications.status', 'args': {}})
    await settle(app)
    settings = app.state['notificationSettings']
    assert settings['telegramEnabled'] is True and settings['telegramChatIdConfigured'] is True
    assert settings['channels']['telegram']['chatIdConfigured'] is True
    assert 'chatId' not in settings['channels']['telegram']
    assert status_receipt['result']['channels']['telegram']['chatIdConfigured'] is True
    assert 'chatId' not in status_receipt['result']['channels']['telegram']
    assert_no_secrets([get_receipt, get_outcome, status_receipt, settings])

    # Newly configured v2 nested channel save also keeps chatId write-only across get/status/test.
    v2_saved = await app.dispatch(
        'notifications.save',
        {'patch': {'channels': {'telegram': {'enabled': True, 'chatId': CHAT}}}},
        origin='ui',
        command_id='v2-save',
    )
    await settle(app)
    v2_outcome = app.state['managementResults']['v2-save']
    assert v2_outcome['phase'] == 'ready'
    v2_status = await agent('dispatch', {'action': 'notifications.status', 'args': {}})
    await settle(app)
    assert_no_secrets([v2_saved, v2_outcome, v2_status, app.state['notificationSettings']])
    assert 'chatId' not in app.state['notificationSettings']['channels']['telegram']
    assert app.state['notificationSettings']['channels']['telegram']['chatIdConfigured'] is True
    assert 'chatId' not in v2_status['result']['channels']['telegram']
    assert v2_status['result']['channels']['telegram']['chatIdConfigured'] is True

    # No caller-supplied command id: the receipt still names a readable result.
    receipt = await agent('dispatch', {'action': 'notifications.test', 'args': {}})
    await settle(app)
    path = '/managementResults/' + receipt['operationId']
    assert path in [row['args']['path'] for row in receipt['state']['_stateAccess']['readback']]
    read = await agent('get_state', {'path': path})
    outcome = app.state['managementResults'][receipt['operationId']]
    assert outcome['phase'] == 'ready' and outcome['error'] is None
    assert set(outcome['result']) == {'testedAt', 'quietHoursActive', 'channels'}
    assert {name: row['status'] for name, row in outcome['result']['channels'].items()} == {
        'ntfy': 'sent', 'telegram': 'sent'}
    assert 'quietHoursActive' in json.dumps(read)
    assert_no_secrets([receipt, read, outcome])
    assert_no_secrets(app.browser_state())
    assert len(network.calls) == 2


async def test_paired_telegram_allow_from_stays_write_only_across_public_get_status_and_test(app, network):
    await app.dispatch('session.create', {'title': 'Paired caller'})
    session_id = app.state['selectedSessionId']

    async def agent(operation, args):
        return await app.app_bridge(operation, {'responseMode': 'receipt', **args}, session_id)

    await app.dispatch(
        'notifications.save',
        {
            'patch': {
                **BOTH,
                'channels': {
                    'telegram': {
                        'enabled': True,
                        'chatId': CHAT,
                        'ownerLabel': '@fixture_owner',
                        'twoWay': {
                            'enabled': False,
                            'dmPolicy': 'allowlist',
                            'allowFrom': [CHAT],
                        },
                    }
                },
            }
        },
        origin='ui',
        command_id='save-paired',
    )
    await settle(app)

    owner = app.management.notifications
    assert owner.read()['channels']['telegram']['chatId'] == CHAT
    assert owner.read()['channels']['telegram']['twoWay']['allowFrom'] == [CHAT]

    public = owner.public()
    tg_public = public['channels']['telegram']
    assert tg_public['paired'] is True
    assert tg_public['chatIdConfigured'] is True
    assert 'chatId' not in tg_public
    assert 'allowFrom' not in tg_public['twoWay']
    assert tg_public['twoWay']['allowFromCount'] == 1
    assert_no_secrets(public)

    get_receipt = await agent('dispatch', {'action': 'notifications.get', 'args': {}, 'id': 'paired-get'})
    await settle(app)
    get_outcome = app.state['managementResults']['paired-get']

    status_receipt = await agent('dispatch', {'action': 'notifications.status', 'args': {}})
    await settle(app)
    assert 'allowFrom' not in status_receipt['result']['channels']['telegram']['twoWay']
    assert status_receipt['result']['channels']['telegram']['twoWay']['allowFromCount'] == 1

    test_receipt = await agent('dispatch', {'action': 'notifications.test', 'args': {'channel': 'telegram'}})
    await settle(app)
    test_outcome = app.state['managementResults'][test_receipt['operationId']]
    assert test_outcome['phase'] == 'ready'
    assert test_outcome['result']['channels']['telegram']['status'] == 'sent'

    assert_no_secrets([
        public,
        get_receipt,
        get_outcome,
        status_receipt,
        test_receipt,
        test_outcome,
        app.state['notificationSettings'],
        app.browser_state(),
    ])


async def test_dispatch_test_is_idempotent_validates_channel_and_reports_failure(app, network):
    await app.dispatch('notifications.save', {'patch': BOTH}, command_id='save')
    await settle(app)
    network.outcomes['telegram'] = 'offline'
    for _ in range(2):
        await app.dispatch('notifications.test', {'channel': 'telegram'}, command_id='test-once')
        await settle(app)
    assert len(network.calls) == 1
    row = app.state['managementResults']['test-once']['result']['channels']['telegram']
    assert row['status'] == 'failed'
    assert_no_secrets(app.browser_state())
    with pytest.raises(AppError):
        await app.dispatch('notifications.test', {'channel': 'email'})
    await app.dispatch('notifications.save', {'patch': {'telegramBotToken': 'bad token'}}, command_id='bad')
    await settle(app)
    assert app.state['managementResults']['bad']['phase'] == 'error'
    assert_no_secrets(app.browser_state())


async def test_completion_failure_notice_stays_generic(app, network):
    await app.dispatch('notifications.save', {'patch': BOTH}, command_id='save')
    await settle(app)
    network.outcomes.update(ntfy='offline', telegram='offline')
    await app._notify_completion(SESSION, generation())
    assert app.state['notificationError']
    assert 'network' in app.state['notificationError'].lower() or 'settings' in app.state['notificationError'].lower()
    assert_no_secrets(app.state['notificationError'])
    assert_no_secrets(app.browser_state())


def test_settings_catalog_points_agents_at_delivery_actions():
    nav._load_catalog.cache_clear()
    matches = {row['id']: row for row in nav.settings_catalog('telegram')['entries']}
    assert {'notifications', 'notifications.telegram', 'notifications.send-test', 'notifications.delivery-actions'} <= set(matches)
    for key in ('notifications', 'notifications.telegram', 'notifications.send-test', 'notifications.delivery-actions'):
        assert matches[key]['pageId'] == 'notifications'
    entry = matches['notifications.delivery-actions']
    assert entry['writeActions'] == ['notifications.save', 'notifications.configure', 'notifications.test']
    assert 'no Settings control' not in entry['guidance']
    fallback = {row['id']: row for row in nav._fallback_entries()}
    assert 'notifications.test' in fallback['notifications.delivery-actions']['writeActions']
    assert 'notifications.test' in fallback['notifications']['writeActions']
