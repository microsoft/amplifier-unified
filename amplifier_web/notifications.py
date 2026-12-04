"""Opt-in browser/ntfy notifications with private delivery credentials."""
import json
import os
from pathlib import Path
import re
import stat
from urllib.parse import urlsplit
from .host.config import write_private

PRESENTATION_DEFAULTS = {'desktop': True, 'preview': False, 'completionBadge': False, 'needsInput': False}

class Notifications:
    def __init__(self,home):
        self.path=Path(home)/'config/notifications.json'
        self.sent=set()
    def read(self):
        if os.name == 'nt':
            from . import windows_files
            try:
                with windows_files.directory(self.path.parent,owned_root=self.path.parent.parent,create=False) as pinned:
                    return json.loads(pinned.read_private(self.path.name,limit=1024*1024))
            except FileNotFoundError:
                pass
        elif self.path.exists():
            return json.loads(self.path.read_text())
        return {'desktop':True,'enabled':False,'server':'https://ntfy.sh','topic':'','token':'','preview':False,'completionBadge':False}
    def public(self):
        value=self.read()
        return {k:v for k,v in value.items() if k not in {'topic','token'}} | {'topicConfigured':bool(value.get('topic')),'tokenConfigured':bool(value.get('token'))}
    def save(self,patch,*,expected=None):
        if set(patch)-{'desktop','enabled','server','topic','token','preview','completionBadge','needsInput'}:raise ValueError('Unknown notification preference')
        if expected is not None:
            if self.reset_snapshot() != expected:
                raise ValueError('Notification preferences changed. Preview Reset again.')
            value=json.loads(expected['text']) if expected['present'] else self.read()
        else:
            value=self.read()
        for key in ('desktop','enabled','preview','completionBadge','needsInput'):
            if key in patch and type(patch[key]) is not bool:raise ValueError('Notification switches must be true or false')
        value.update(patch)
        self.validate_delivery(value)
        write_private(self.path,json.dumps(value),owned_root=self.path.parent.parent)
        return self.public()
    @staticmethod
    def validate_delivery(value):
        if not isinstance(value.get('server'),str):raise ValueError('Enter an HTTPS notification server URL')
        url=urlsplit(value['server'])
        if url.scheme!='https' or not url.hostname or url.username or url.password or url.query or url.fragment:raise ValueError('Enter an HTTPS notification server URL')
        if value.get('topic') and not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',value['topic']):raise ValueError('Topics use letters, numbers, dashes and underscores')
        if value.get('enabled') and not value.get('topic'):raise ValueError('Set a notification topic before enabling delivery')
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
        result = self.save({**PRESENTATION_DEFAULTS, 'enabled': False,
            'server': 'https://ntfy.sh', 'topic': '', 'token': ''}, expected=expected)
        from .reset_retention import _sync_directory
        _sync_directory(self.path.parent)
        return result
    async def send(self,session,generation):
        identity=generation.get('generation_id')
        if not identity or identity in self.sent:return
        self.sent.add(identity)
        value=self.read()
        if not value.get('enabled'):return
        message=generation.get('text') if value.get('preview') else 'Your Amplifier response is ready.'
        import aiohttp
        headers={'Authorization':'Bearer '+value['token']} if value.get('token') else {}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as client:
            async with client.post(value['server'].rstrip('/'),headers=headers,json={'topic':value['topic'],'title':session.get('title','Amplifier'),'message':(message or 'Response ready')[:1000]}) as response:
                if response.status>=400:raise RuntimeError('Notification delivery failed; check the server and credentials')
