"""Owned payload diagnostics retain effects without changing the original files."""
import hashlib
from pathlib import Path
import runpy


def test_payload_snapshot_distinguishes_preexisting_and_runtime_changes(tmp_path):
    helpers = runpy.run_path(str(Path(__file__).with_name('fixtures') / 'consumer_fixture_diagnostics.py'))
    payload = tmp_path / 'payload'; payload.mkdir()
    stable = payload / 'stable.py'; stable.write_bytes(b'stable')
    changed = payload / 'changed.py'; changed.write_bytes(b'old')
    removed = payload / 'removed.py'; removed.write_bytes(b'remove')
    before = helpers['payload_snapshot'](payload)
    changed.write_bytes(b'new content'); removed.unlink()
    added = payload / '__pycache__/added.pyc'; added.parent.mkdir(); added.write_bytes(b'new cache')
    after = helpers['payload_snapshot'](payload)
    result = helpers['payload_changes'](before, after)
    assert result['counts'] == {'added': 1, 'removed': 1, 'changed': 1}
    assert result['added'][0]['path'] == '__pycache__/added.pyc'
    assert result['added'][0]['size'] == len(b'new cache')
    assert result['changed'][0]['before']['sha256'] == hashlib.sha256(b'old').hexdigest()
    assert result['changed'][0]['after']['sha256'] == hashlib.sha256(b'new content').hexdigest()
    assert result['removed'][0]['path'] == 'removed.py'
    assert stable.read_bytes() == b'stable' and changed.read_bytes() == b'new content'
    assert added.read_bytes() == b'new cache' and not removed.exists()
    assert helpers['payload_snapshot'](payload) == after


def test_payload_change_details_are_bounded_without_losing_counts():
    helpers = runpy.run_path(str(Path(__file__).with_name('fixtures') / 'consumer_fixture_diagnostics.py'))
    rows = [{'path': f'cache/{index}', 'size': 1} for index in range(150)]
    result = helpers['payload_changes']([], rows)
    assert result['counts']['added'] == 150
    assert len(result['added']) == 100 and result['truncated'] is True
