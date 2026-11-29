import runpy
import socket
from pathlib import Path

import pytest


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="POSIX local handoff only")
def test_handoff_preflight_exchanges_real_local_messages_and_removes_endpoint(tmp_path, monkeypatch):
    module = runpy.run_path(str(Path(__file__).parent / "fixtures/consumer_macos_network.py"))
    monkeypatch.setattr(module["tempfile"], "tempdir", str(tmp_path))
    assert module["unix_handoff"]() == {"localUnixHandoff": True}
    assert not list(tmp_path.iterdir())
