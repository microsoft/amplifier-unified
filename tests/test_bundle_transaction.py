"""Bundle changes keep saved UTF-8 history intact, including on Windows."""
import base64
import json
import os
from pathlib import Path

import pytest

from amplifier_web import bundle_selection
from amplifier_web.bundle_selection import BundleTransaction
from amplifier_web.host.config import app_home, write_private
from amplifier_web.host.storage import SessionStore

# UTF-8 for U+201D includes 0x9D, which cp1252 cannot decode. U+2028 and
# U+0085 split str.splitlines(), but are not JSONL record boundaries.
TEXT = '“Saved 项目” — café\u2028next\u0085end'
ROWS = [{'role': 'system', 'content': 'Old instructions'},
        {'content': TEXT, 'role': 'user'},
        {'role': 'developer', 'content': 'Old developer text'},
        {'role': 'assistant', 'content': 'Done “so”', 'tool_calls': [{'id': 'call', 'name': 'bash', 'arguments': {}}]},
        {'role': 'tool', 'tool_call_id': 'call', 'name': 'bash', 'content': 'résultat'}]


@pytest.fixture
def legacy_locale(monkeypatch):
    """Model a Windows process using cp1252 for an implicit text read."""
    def read_text(path, encoding=None, errors=None, **kwargs):
        return path.read_bytes().decode(encoding or 'cp1252', errors or 'strict')
    monkeypatch.setattr(Path, 'read_text', read_text)


def row_bytes(row):
    # Deliberately unlike the app's serialization: retained rows must not
    # be decoded and re-encoded into a different form.
    return json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def seed(tmp_path, *, padding=0):
    home = app_home()
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    transaction = BundleTransaction(home, workspace, 'source')
    transaction.native.mkdir(parents=True)
    rows = ROWS + [{'role': 'user', 'content': 'x' * padding}] * bool(padding)
    files = {
        'transcript.jsonl': b''.join(row_bytes(row) + b'\n' for row in rows),
        'transcript.jsonl.backup': b''.join(row_bytes(row) + b'\n' for row in rows[:2]),
        'metadata.json': json.dumps({'bundle_name': 'anchors', 'name': 'Café “plan”', 'working_dir': str(workspace)},
                                    ensure_ascii=False, indent=2).replace('\n', '\r\n').encode('utf-8'),
    }
    for name, content in files.items():
        (transaction.native / name).write_bytes(content)
    # The private writer creates and validates the app-owned session folder.
    write_private(transaction.local / 'configuration.json', '{"tools":[{"module":"old-tool"}]}')
    write_private(transaction.local / 'control-state.json', json.dumps(
        {'selection': {'instance': 'test', 'model': 'chosen', 'effort': 'high'}, 'goal': None, 'mode': 'old'}))
    return transaction, rows


def saved(transaction):
    return {key: path.read_bytes() if path.exists() else None for key, path in transaction.paths.items()}


def test_bundle_change_keeps_history_bytes_and_restores_them(tmp_path, legacy_locale):
    transaction, rows = seed(tmp_path)
    before = saved(transaction)
    transaction.begin()
    transaction.select('work')
    kept = [row for row in rows if row['role'] not in {'system', 'developer'}]
    assert (transaction.native / 'transcript.jsonl').read_bytes() == b''.join(row_bytes(row) + b'\n' for row in kept)
    metadata = json.loads((transaction.native / 'metadata.json').read_bytes())
    assert metadata['bundle_name'] == metadata['bundle'] == 'work' and metadata['name'] == 'Café “plan”'
    assert not (transaction.local / 'configuration.json').exists()
    assert json.loads((transaction.local / 'control-state.json').read_bytes()) == {
        'selection': {'instance': 'test', 'model': 'chosen', 'effort': 'high'}, 'goal': None}
    journal = json.loads(transaction.path.read_bytes())
    assert journal['version'] == 2
    assert {key: base64.b64decode(value) if value is not None else None
            for key, value in journal['files'].items()} == before
    with pytest.raises(ValueError, match='needs recovery'):
        BundleTransaction(transaction.local.parent.parent, tmp_path / 'workspace', 'source').begin()
    assert BundleTransaction(transaction.local.parent.parent, tmp_path / 'workspace', 'source').restore()
    assert saved(transaction) == before and not transaction.path.exists()


def test_committed_bundle_change_leaves_no_journal(tmp_path, legacy_locale):
    transaction, _ = seed(tmp_path)
    transaction.begin()
    transaction.select('work')
    transaction.commit()
    assert not transaction.path.exists() and not transaction.restore()
    assert json.loads((transaction.native / 'metadata.json').read_bytes())['bundle_name'] == 'work'


def test_long_history_is_journaled_and_restored(tmp_path, legacy_locale):
    # Larger than the Windows private writer's 1 MiB limit.
    transaction, _ = seed(tmp_path, padding=1_300_000)
    before = saved(transaction)
    assert len(before['native/transcript.jsonl']) > 1024 * 1024
    transaction.begin()
    transaction.select('work')
    assert transaction.path.stat().st_size > 1024 * 1024
    assert transaction.restore() and saved(transaction) == before


@pytest.mark.parametrize('windows', [False, True])
def test_journal_of_an_earlier_app_version_is_recovered(tmp_path, monkeypatch, windows):
    """On Windows v1's private writer never changed external shared history."""
    transaction, _ = seed(tmp_path)
    before = saved(transaction)
    journal = {key: None if content is None else content.decode('utf-8').replace('\r\n', '\n')
               for key, content in before.items()}
    if windows:
        # An earlier Windows text read could also have silently misdecoded
        # the UTF-8 bytes. That text must never overwrite untouched originals.
        journal.update({key: 'misdecoded legacy text' for key in journal if key.startswith('native/')})
    write_private(transaction.path, json.dumps({'version': 1, 'files': journal}))
    (transaction.local / 'configuration.json').unlink()
    write_private(transaction.local / 'control-state.json', '{"goal": null}')
    if not windows:
        (transaction.native / 'transcript.jsonl').write_bytes(b'changed by the earlier version\n')
    monkeypatch.setattr(bundle_selection, '_WINDOWS', windows)
    assert transaction.restore() and not transaction.path.exists()
    after = saved(transaction)
    for key, content in before.items():
        if windows and key.startswith('native/'):
            assert after[key] == content, key
        else:
            assert after[key] == (None if content is None else journal[key].encode('utf-8')), key
    monkeypatch.setattr(bundle_selection, '_WINDOWS', os.name == 'nt')
    transaction.begin()
    transaction.select('work')
    transaction.commit()
    assert json.loads((transaction.native / 'metadata.json').read_bytes())['bundle_name'] == 'work'


def test_unknown_journal_is_refused_and_kept(tmp_path):
    transaction, _ = seed(tmp_path)
    before = saved(transaction)
    write_private(transaction.path, json.dumps({'version': 3, 'files': {key: None for key in before}}))
    with pytest.raises(ValueError, match='cannot be recovered automatically'):
        transaction.restore()
    assert transaction.path.exists() and saved(transaction) == before


def test_history_store_is_reached_through_its_own_writer(tmp_path, monkeypatch):
    transaction, _ = seed(tmp_path)
    private = []
    real = bundle_selection.write_private
    monkeypatch.setattr(bundle_selection, 'write_private', lambda path, content: (private.append(Path(path)), real(path, content))[1])
    assert not transaction.native.is_relative_to(app_home())
    transaction.begin()
    transaction.select('work')
    transaction.restore()
    assert private and all(path.is_relative_to(app_home()) for path in private)
    assert SessionStore.for_app(app_home(), tmp_path / 'workspace').directory('source') == transaction.native


@pytest.mark.parametrize('ending', [b'\n', b'\r\n'])
def test_kept_rows_retain_line_endings_and_unterminated_last_row(tmp_path, ending):
    transaction, rows = seed(tmp_path)
    original = ending.join(row_bytes(row) for row in rows)
    (transaction.native / 'transcript.jsonl').write_bytes(original)
    transaction.begin()
    transaction.select('work')
    kept = [row_bytes(row) for row in rows if row['role'] not in {'system', 'developer'}]
    assert (transaction.native / 'transcript.jsonl').read_bytes() == ending.join(kept)
    assert transaction.restore()
    assert (transaction.native / 'transcript.jsonl').read_bytes() == original
