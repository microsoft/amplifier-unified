"""Fixed runtime-isolation integration through the qualified hosted lifecycle."""
import os

import pytest

from test_gemini_media_dtu_native import run_in_independent_prepared_guest

pytestmark = pytest.mark.skipif(os.environ.get('CHECK_SUITE') != 'runtime-isolation-native',
                               reason='Manual runtime-isolation-native owns this hosted guest')


async def test_runtime_isolation_in_independent_prepared_guest(monkeypatch):
    await run_in_independent_prepared_guest(monkeypatch, name='runtime-isolation',
        probe='python tests/fixtures/runtime_isolation_dtu_probe.py')
