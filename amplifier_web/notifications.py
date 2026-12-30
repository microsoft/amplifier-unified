"""Opt-in browser, ntfy and outbound-only Telegram notifications with private credentials.

Telegram is delivery only: there is no webhook, polling or command handling.
"""
import asyncio
from collections import OrderedDict
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import stat
import time
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo
from .host.config import write_private

logger = logging.getLogger(__name__)

PRESENTATION_DEFAULTS = {'desktop': True, 'preview': False, 'completionBadge': False, 'needsInput': False}
# Delivery settings cleared by Start fresh and filled into older saved files.
DELIVERY_DEFAULTS = {
    'enabled': False, 'server': 'https://ntfy.sh', 'topic': '', 'token': '',
    'telegramEnabled': False, 'telegramBotToken': '', 'telegramChatId': '',
    'quietHoursEnabled': False, 'quietHoursStart': '22:00', 'quietHoursEnd': '07:00',
    'quietHoursTimezone': '',
}
# needsInput stays absent until saved, as in earlier preference files.
DEFAULTS = {'desktop': True, 'preview': False, 'completionBadge': False, **DELIVERY_DEFAULTS}
# Write-only values: saved privately and only reported as configured or not.
PRIVATE_KEYS = ('topic', 'token', 'telegramBotToken', 'telegramChatId')
_SWITCHES = ('desktop', 'enabled', 'preview', 'completionBadge', 'needsInput',
             'telegramEnabled', 'quietHoursEnabled')
_TEXT = ('topic', 'token', 'telegramBotToken', 'telegramChatId', 'quietHoursStart',
         'quietHoursEnd', 'quietHoursTimezone')

CHANNELS = ('ntfy', 'telegram')
_ENABLED_KEY = {'ntfy': 'enabled', 'telegram': 'telegramEnabled'}
_REQUIRED = {'ntfy': ('topic',), 'telegram': ('telegramBotToken', 'telegramChatId')}
_FAILURE = {
    'ntfy': 'ntfy delivery failed; check the server and credentials.',
    'telegram': 'Telegram delivery failed; check the bot token and chat ID.',
}
SENT_LIMIT = 2048
MESSAGE_LIMIT = 1000
TITLE_LIMIT = 200
GENERIC_MESSAGE = 'Your Amplifier response is ready.'
TEST_MESSAGE = 'Amplifier test notification.'

_BOT_TOKEN = re.compile(r'[0-9]{1,20}:[A-Za-z0-9_-]{1,256}')
_CHAT_ID = re.compile(r'-?[0-9]{1,32}|@[A-Za-z0-9_]{5,64}')
_CLOCK = re.compile(r'([01][0-9]|2[0-3]):([0-5][0-9])')
_REDACTIONS = (
    (re.compile(r'(?i)\b(bearer)\s+[A-Za-z0-9._~+/=:-]{6,}'), r'\1 [redacted]'),
    (re.compile(r'(?i)bot[0-9]{1,20}:[A-Za-z0-9_-]+'), 'bot[redacted]'),
    (re.compile(r'(?<![0-9])[0-9]{8,}:[A-Za-z0-9_-]{30,}'), '[redacted]'),
    (re.compile(r'(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{6,}'), '[redacted]'),
    (re.compile(r'(?<![A-Za-z0-9])(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{6,}'), '[redacted]'),
)


class DeliveryError(RuntimeError):
    """A delivery failure whose text is safe to show and log."""


def redact_preview(text: str, *, secrets=()) -> str:
    """Remove saved and recognizable credentials before text leaves this computer.

    ``secrets`` are removed verbatim whatever their length: a short saved token
    cannot be told apart from ordinary text by its shape alone.
    """
    # One pass, longest first, so one secret cannot leave part of another behind.
    known = sorted({s for s in secrets if isinstance(s, str) and s}, key=len, reverse=True)
    if known:
        text = re.sub('|'.join(map(re.escape, known)), '[redacted]', text)
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _minutes(value):
    match = _CLOCK.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise ValueError('Quiet hours use 24-hour HH:MM times')
    return int(match[1]) * 60 + int(match[2])


def _zone(name):
    """Return the named IANA zone, or None for this computer's local time."""
    if name == '':
        return None
    try:
        if isinstance(name, str):
            return ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        pass
    raise ValueError('Enter an IANA time zone such as America/Los_Angeles, or leave it blank')


def in_quiet_hours(value, now=None) -> bool:
    """Whether automatic pushes are paused. The end minute is not quiet.

    A naive ``now`` is already wall time in the configured zone.
    """
    if not value.get('quietHoursEnabled'):
        return False
    start = _minutes(value.get('quietHoursStart', DEFAULTS['quietHoursStart']))
    end = _minutes(value.get('quietHoursEnd', DEFAULTS['quietHoursEnd']))
    zone = _zone(value.get('quietHoursTimezone', ''))
    if now is None:
        now = datetime.now(zone)
    elif now.tzinfo is not None:
        now = now.astimezone(zone)
    current = now.hour * 60 + now.minute
    if start <= end:
        return start <= current < end
    return current >= start or current < end


async def _post(channel, url, payload, *, failed_status=400, **options):
    import aiohttp
    status = None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as client:
            async with client.post(url, json=payload, **options) as response:
                status = response.status
    except Exception:
        pass
    # Raised outside the handler: no chained exception can carry the URL or headers.
    if status is None or status >= failed_status:
        raise DeliveryError(_FAILURE[channel])


async def _deliver_ntfy(value, title, message):
    headers = {'Authorization': 'Bearer ' + value['token']} if value.get('token') else {}
    await _post('ntfy', value['server'].rstrip('/'),
                {'topic': value['topic'], 'title': title, 'message': message}, headers=headers)


async def _deliver_telegram(value, title, message):
    token = value['telegramBotToken']
    # The token becomes part of the URL, so a hand-edited value is checked again.
    if not isinstance(token, str) or not _BOT_TOKEN.fullmatch(token):
        raise DeliveryError(_FAILURE['telegram'])
    text = message if message == GENERIC_MESSAGE else f'{title}\n\n{message}'
    await _post('telegram', f'https://api.telegram.org/bot{token}/sendMessage',
                {'chat_id': value['telegramChatId'], 'text': text[:MESSAGE_LIMIT],
                 'disable_web_page_preview': True},
                failed_status=300, allow_redirects=False)


async def _attempt(channel, value, title, message):
    """Deliver one channel; return None, or a safe failure description."""
    deliver = _deliver_ntfy if channel == 'ntfy' else _deliver_telegram
    try:
        await deliver(value, title, message)
    except Exception:
        return _FAILURE[channel]
    return None


class Notifications:
    def __init__(self,home):
        self.path=Path(home)/'config/notifications.json'
        self.sent=OrderedDict()
    def read(self):
        """Saved preferences over defaults. Reading never writes or migrates."""
        if os.name == 'nt':
            from . import windows_files
            try:
                with windows_files.directory(self.path.parent,owned_root=self.path.parent.parent,create=False) as pinned:
                    return {**DEFAULTS, **json.loads(pinned.read_private(self.path.name,limit=1024*1024))}
            except FileNotFoundError:
                pass
        elif self.path.exists():
            return {**DEFAULTS, **json.loads(self.path.read_text())}
        return dict(DEFAULTS)
    def public(self):
        value=self.read()
        return ({'needsInput': False} | {k:v for k,v in value.items() if k not in PRIVATE_KEYS}
                | {k+'Configured': bool(value.get(k)) for k in PRIVATE_KEYS})
    def save(self,patch,*,expected=None):
        if set(patch)-(set(DEFAULTS)|set(PRESENTATION_DEFAULTS)):raise ValueError('Unknown notification preference')
        if expected is not None:
            if self.reset_snapshot() != expected:
                raise ValueError('Notification preferences changed. Preview Reset again.')
            value=json.loads(expected['text']) if expected['present'] else self.read()
        else:
            value=self.read()
        for key in _SWITCHES:
            if key in patch and type(patch[key]) is not bool:raise ValueError('Notification switches must be true or false')
        for key in _TEXT:
            if key in patch and type(patch[key]) is not str:raise ValueError('Notification connection and schedule settings must be text')
        value.update(patch)
        self.validate_delivery(value)
        write_private(self.path,json.dumps(value),owned_root=self.path.parent.parent)
        return self.public()
    @staticmethod
    def validate_delivery(value):
        """Check saved or about-to-be-saved settings. Messages never echo values."""
        value = {**DELIVERY_DEFAULTS, **value}
        if not isinstance(value['server'],str):raise ValueError('Enter an HTTPS notification server URL')
        url=urlsplit(value['server'])
        if url.scheme!='https' or not url.hostname or url.username or url.password or url.query or url.fragment:raise ValueError('Enter an HTTPS notification server URL')
        if value['topic'] and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',value['topic']):raise ValueError('Topics use letters, numbers, dashes and underscores')
        if value['enabled'] and not value['topic']:raise ValueError('Set a notification topic before enabling delivery')
        token, chat = value['telegramBotToken'], value['telegramChatId']
        if token != '' and not (isinstance(token, str) and _BOT_TOKEN.fullmatch(token)):
            raise ValueError('Enter a Telegram bot token as digits, a colon and the token, without spaces')
        if chat != '' and not (isinstance(chat, str) and _CHAT_ID.fullmatch(chat)):
            raise ValueError('Enter a numeric Telegram chat ID or an @channel name')
        if value['telegramEnabled'] and not (token and chat):
            raise ValueError('Set a Telegram bot token and chat ID before enabling delivery')
        start, end = _minutes(value['quietHoursStart']), _minutes(value['quietHoursEnd'])
        _zone(value['quietHoursTimezone'])
        if value['quietHoursEnabled'] and start == end:
            raise ValueError('Choose different quiet hours start and end times')
    def reset_snapshot(self):
        """Read one private bounded preference file, retaining an absence witness."""
        if os.name == 'nt':
            from .clean_start_reset import private_snapshot
            snapshot = private_snapshot(self.path, self.path.parent.parent)
            raw = snapshot['content']
            if raw is None:
                return {'present':False,'parent':snapshot['parents'],'text':None,'identity':None}
            self._reset_value(raw)
            return {'present':True,'parent':snapshot['parents'],'text':raw.decode('utf-8'),
                    'identity':snapshot['identity']}
        from .staged_sources import owned_path
        home=self.path.parent.parent
        owned_path(self.path,home)
        try:
            parent=self.path.parent.lstat()
        except FileNotFoundError:
            return {'present':False,'parent':None,'text':None,'identity':None}
        if not stat.S_ISDIR(parent.st_mode) or parent.st_uid!=os.getuid() or parent.st_mode&0o077:
            raise ValueError('Notification preferences need their existing private folder.')
        stamp={'device':parent.st_dev,'inode':parent.st_ino,'mode':parent.st_mode,'uid':parent.st_uid}
        try:
            fd=os.open(self.path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
        except FileNotFoundError:
            return {'present':False,'parent':stamp,'text':None,'identity':None}
        with os.fdopen(fd,'rb') as stream:
            info=os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1
                    or info.st_mode&0o077 or info.st_size>1024*1024):
                raise ValueError('Notification preferences are not a private bounded file.')
            raw=stream.read(1024*1024+1)
        if len(raw)!=info.st_size or len(raw)>1024*1024:
            raise ValueError('Notification preferences changed while being read.')
        self._reset_value(raw)
        return {'present':True,'parent':stamp,'text':raw.decode('utf-8'),
                'identity':{'device':info.st_dev,'inode':info.st_ino,'mode':info.st_mode,'uid':info.st_uid,
                            'size':info.st_size,'mtime':info.st_mtime_ns}}
    def _reset_value(self,raw):
        value=json.loads(raw)
        if not isinstance(value,dict):raise ValueError('Notification preferences are not an object.')
        if any(key in value and type(value[key]) is not bool for key in PRESENTATION_DEFAULTS):
            raise ValueError('Notification switches must be true or false.')
        if any(value.get(key,default)!=default for key,default in PRESENTATION_DEFAULTS.items()):
            # Refuse a known unsupported writer input before reset intent. This
            # reuses the file owner's validation; it never edits delivery fields.
            self.validate_delivery(value)
    def reset_needed(self,snapshot):
        value=json.loads(snapshot['text']) if snapshot['present'] else {}
        return any(value.get(key,default)!=default for key,default in PRESENTATION_DEFAULTS.items())
    def reset_presentation(self,expected):
        if self.reset_snapshot()!=expected:
            raise ValueError('Notification preferences changed. Preview Reset again.')
        if not self.reset_needed(expected):
            return self.public()
        result=self.save(PRESENTATION_DEFAULTS,expected=expected)
        # The aggregate reset receipt cannot outrun the file participant's
        # durable rename. A refused fsync remains an unknown file outcome.
        from .reset_retention import _sync_directory
        _sync_directory(self.path.parent)
        return result
    def clean_start(self, expected):
        """Clear only this owner's named presentation and delivery settings."""
        if self.reset_snapshot() != expected:
            raise ValueError('Notification settings changed. Preview Start fresh again.')
        if not expected['present']:
            return self.public()
        result = self.save({**PRESENTATION_DEFAULTS, **DELIVERY_DEFAULTS}, expected=expected)
        from .reset_retention import _sync_directory
        _sync_directory(self.path.parent)
        return result
    def _claim(self, identity, channel):
        key = (identity, channel)
        if key in self.sent:
            return False
        self.sent[key] = None
        while len(self.sent) > SENT_LIMIT:
            self.sent.popitem(last=False)
        return True
    async def send(self,session,generation):
        identity=generation.get('generation_id')
        if not identity:return
        # Claim every channel before reading: a later enable or the end of quiet
        # hours never delivers an older response.
        claimed = [channel for channel in CHANNELS if self._claim(identity, channel)]
        if not claimed:return
        value=self.read()
        channels = [channel for channel in claimed if value.get(_ENABLED_KEY[channel])]
        if not channels or in_quiet_hours(value):return
        # Without previews nothing from the conversation leaves, including its title.
        title, message = 'Amplifier', GENERIC_MESSAGE
        if value.get('preview'):
            secrets = (value.get('telegramBotToken'), value.get('token'))
            # Redact before truncating so a cut cannot leave part of a credential.
            title = redact_preview(str(session.get('title') or title), secrets=secrets)[:TITLE_LIMIT]
            message = redact_preview(generation.get('text') or 'Response ready',
                                     secrets=secrets)[:MESSAGE_LIMIT]
        results = await asyncio.gather(*(_attempt(channel, value, title, message) for channel in channels))
        failures = [detail for detail in results if detail]
        if len(failures) == len(channels):
            raise DeliveryError('Notification delivery failed. ' + ' '.join(failures))
        for detail in failures:
            logger.warning('%s', detail)
    async def test_delivery(self, channel='all'):
        """Send a fixed test message now, including during quiet hours.

        ``all`` covers channels that are turned on. Naming a channel also tests
        saved credentials that are not yet turned on.
        """
        if channel not in ('all', *CHANNELS):
            raise ValueError('Choose all, ntfy or telegram')
        value = self.read()
        quiet = in_quiet_hours(value)
        rows, pending = {}, []
        for name in CHANNELS:
            configured = all(value.get(key) for key in _REQUIRED[name])
            enabled = bool(value.get(_ENABLED_KEY[name]))
            if channel not in ('all', name):
                detail = 'Not requested.'
            elif not configured:
                detail = 'Not set up.'
            elif channel == 'all' and not enabled:
                detail = 'Turned off. Test this channel by name to send anyway.'
            else:
                detail = ''
                pending.append(name)
            rows[name] = {'configured': configured, 'enabled': enabled,
                          'status': 'skipped', 'detail': detail}
        results = await asyncio.gather(*(_attempt(name, value, 'Amplifier', TEST_MESSAGE) for name in pending))
        for name, failure in zip(pending, results):
            rows[name].update(status='failed' if failure else 'sent',
                              detail=failure or 'Test notification accepted for delivery.')
        return {'testedAt': time.time(), 'quietHoursActive': quiet, 'channels': rows}
