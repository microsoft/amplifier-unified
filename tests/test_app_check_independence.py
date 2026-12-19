"""Failed app metadata refresh keeps a staged app receipt intact."""
import copy
from unittest.mock import Mock

import pytest

from amplifier_web import app_updates, release_channels
from amplifier_web.app_updates import check as real_application_check
from test_pending_app_updates import waiting  # noqa: F401
from test_updates import app, repo  # noqa: F401


def metadata_failure(monkeypatch, reason='unavailable'):
    """Leave app_updates.check real; fail its synchronous channel resolver."""
    error = {'invalid_response': ValueError, 'timeout': TimeoutError,
             'unavailable': RuntimeError}[reason]
    reader = Mock(side_effect=error('SECRET metadata endpoint'))
    monkeypatch.setattr(release_channels, 'resolve', reader)
    return reader


@pytest.mark.parametrize('reason', ['unavailable', 'invalid_response', 'timeout'])
async def test_prepared_app_failed_refresh_keeps_exact_receipt_and_never_checks_components(
        waiting, monkeypatch, reason):
    w = waiting
    monkeypatch.setattr(app_updates, 'check', real_application_check)
    reader = metadata_failure(monkeypatch, reason)
    before = copy.deepcopy(w.state['application'])
    sequence = copy.deepcopy(w.state['sequence'])
    installs = list(w.installs)
    # The real manager dispatches to the canonical app_updates.check_staged.
    # waiting's inventory guard fails if it ever reaches old-host components.
    await w.manager.check()
    assert w.state['pendingApp'] == w.original
    assert w.state['application'] == before
    assert w.state['sequence'] == sequence and w.state['phase'] == 'app-staged'
    assert w.state['applicationCheckWarning'] and not w.state.get('error')
    assert not w.state['applicationCheckPending']
    for _ in range(3):
        await w.manager.tick()  # Still busy: no repeated refresh or replacement.
    reader.assert_called_once_with('recommended')
    assert w.state['pendingApp'] == w.original
    assert w.installs == installs and not w.promotions and not w.restarts
