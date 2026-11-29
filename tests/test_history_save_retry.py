"""A history save on Windows waits out a short refusal of its file replace.

Windows refuses a replace while another process has the target open without
delete sharing. The first cases stand in for that refusal, so they run on every
system. The last two use a real reader: on Windows the refusal is real.
"""
import json
import sys

import pytest

from amplifier_foundation.session.history import SessionHistoryStore
from amplifier_web.host import storage
from amplifier_web.host.storage import SessionStore

ROWS = [{'role': 'user', 'content': 'Keep my question'}]
MORE = ROWS + [{'role': 'assistant', 'content': 'Saved answer'}]


def refusal(code=5):
    """What Foundation's legacy writer raises for a refused replace."""
    cause = PermissionError(13, 'Access is denied')
    cause.winerror = code
    error = OSError('Failed to write atomically to metadata.json: [WinError 5] Access is denied')
    error.__cause__ = cause
    return error


def refuse(monkeypatch, errors):
    """The next saves raise these errors in turn; later saves are real."""
    calls, waits, pending = [], [], list(errors)
    real = SessionHistoryStore.save

    def save(self, *args, **kwargs):
        calls.append(1)
        if pending:
            raise pending.pop(0)
        return real(self, *args, **kwargs)

    monkeypatch.setattr(SessionHistoryStore, 'save', save)
    monkeypatch.setattr(storage.time, 'sleep', waits.append)
    return calls, waits


def saved(store):
    rows, metadata = store.load('root')
    return rows, metadata.get('status')


def test_refused_replace_is_tried_again_on_windows(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', ROWS, {'status': 'idle'})
    monkeypatch.setattr(storage, '_WINDOWS', True)
    private = PermissionError(13, 'The process cannot access the file')
    private.winerror = 32  # Foundation's private Windows writer raises this one.
    calls, waits = refuse(monkeypatch, [refusal(), private])
    assert store.save('root', MORE, {'status': 'working'}) == MORE
    assert len(calls) == 3 and waits == list(storage._SAVE_RETRY_DELAYS[:2])
    assert saved(store) == (MORE, 'working')


def test_replace_refused_for_too_long_fails_after_a_bounded_wait(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', ROWS, {'status': 'idle'})
    monkeypatch.setattr(storage, '_WINDOWS', True)
    last = refusal()
    calls, waits = refuse(monkeypatch, [refusal() for _ in storage._SAVE_RETRY_DELAYS] + [last])
    with pytest.raises(OSError) as caught:
        store.save('root', MORE, {'status': 'working'})
    assert caught.value is last  # The error of the last attempt, unchanged.
    assert len(calls) == len(storage._SAVE_RETRY_DELAYS) + 1
    assert waits == list(storage._SAVE_RETRY_DELAYS) and 0.9 < sum(waits) < 1.1
    assert saved(store) == (ROWS, 'idle')


def test_other_systems_do_not_try_again(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', ROWS, {'status': 'idle'})
    monkeypatch.setattr(storage, '_WINDOWS', False)
    calls, waits = refuse(monkeypatch, [refusal()])
    with pytest.raises(OSError):
        store.save('root', MORE, {'status': 'working'})
    assert len(calls) == 1 and waits == []


@pytest.mark.parametrize('error', ['disk-full', 'other-windows-code', 'cause-is-not-a-refusal', 'value'])
def test_another_error_is_not_tried_again_on_windows(tmp_path, monkeypatch, error):
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', ROWS, {'status': 'idle'})
    monkeypatch.setattr(storage, '_WINDOWS', True)
    wrapped = OSError('Failed to write atomically to metadata.json: disk full')
    wrapped.__cause__ = OSError(28, 'No space left on device')
    raised = {'disk-full': OSError(28, 'No space left on device'), 'other-windows-code': refusal(1224),
              'cause-is-not-a-refusal': wrapped, 'value': ValueError('Invalid native history')}[error]
    calls, waits = refuse(monkeypatch, [raised])
    with pytest.raises(type(raised)) as caught:
        store.save('root', MORE, {'status': 'working'})
    assert caught.value is raised and len(calls) == 1 and waits == []


def real_waits(monkeypatch):
    """Record each wait of the save, and still wait."""
    waits, sleep = [], storage.time.sleep
    monkeypatch.setattr(storage.time, 'sleep', lambda seconds: (waits.append(seconds), sleep(seconds))[1])
    return waits


def test_save_goes_on_when_a_reader_lets_go_of_metadata(tmp_path, monkeypatch):
    """A real reader without delete sharing closes during the first wait; the save succeeds."""
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', ROWS, {'status': 'idle'})
    reader = (store.directory('root') / 'metadata.json').open('rb')
    waits, sleep = [], storage.time.sleep

    def wait(seconds):
        waits.append(seconds)
        reader.close()  # The other program lets go of the file.
        sleep(seconds)

    monkeypatch.setattr(storage.time, 'sleep', wait)
    try:
        assert store.save('root', MORE, {'status': 'working'}) == MORE
    finally:
        reader.close()
    # On Windows the replace is refused while the reader lives. Other systems replace at once.
    assert waits == ([storage._SAVE_RETRY_DELAYS[0]] if sys.platform == 'win32' else [])
    assert saved(store) == (MORE, 'working')
    assert not list(store.directory('root').glob('*.tmp'))


def test_reader_that_keeps_metadata_open_fails_on_windows_and_a_later_save_repairs(tmp_path, monkeypatch):
    """The refusal is real on Windows, the wait is bounded, and nothing is lost."""
    store = SessionStore(tmp_path / 'sessions')
    store.save('root', ROWS, {'status': 'idle'})
    waits = real_waits(monkeypatch)
    path = store.directory('root') / 'metadata.json'
    with path.open('rb'):
        if sys.platform == 'win32':
            with pytest.raises(OSError) as caught:
                store.save('root', MORE, {'status': 'working'})
            assert storage._replace_refused(caught.value)
            assert waits == list(storage._SAVE_RETRY_DELAYS)
            # The transcript is published before the metadata; the old metadata is whole.
            assert json.loads(path.read_text(encoding='utf-8'))['status'] == 'idle'
        else:
            assert store.save('root', MORE, {'status': 'working'}) == MORE
            assert waits == []
    assert not list(store.directory('root').glob('*.tmp'))
    assert store.save('root', MORE, {'status': 'working'}) == MORE
    assert saved(store) == (MORE, 'working')
