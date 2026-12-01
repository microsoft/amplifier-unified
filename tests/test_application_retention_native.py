"""Real native observations; no task registration or installed app changes."""
import os
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import uuid

import pytest

pytestmark = pytest.mark.skipif(os.name != 'nt', reason='Requires native Windows process and private-file APIs')


def test_current_account_observer_sees_real_child_before_removal():
    from amplifier_web.application_retention import _own_windows_pids, process_references
    marker = 'amplifier-retention-' + uuid.uuid4().hex
    process = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c', 'import time;time.sleep(90)', marker],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        assert os.getpid() in _own_windows_pids()
        assert process.pid in _own_windows_pids()
        assert process_references([marker]) == [marker]
        assert process.poll() is None  # The observer never uses os.kill(pid, 0).
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_query_only_native_reader_resolves_missing_cim_fields_for_real_child():
    from amplifier_web.application_retention import _windows_process_text
    marker = 'amplifier-native-arguments-' + uuid.uuid4().hex
    process = subprocess.Popen([sys.executable, '-I', '-S', '-B', '-c', 'import time;time.sleep(90)', marker],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        # Only the CIM omission is supplied. Native identity and command line
        # come from the actual child handle with no privileged access or mocks.
        observed = _windows_process_text(json.dumps({'values': [], 'seen': [process.pid], 'missing': [{
            'pid': process.pid, 'name': 'python.exe', 'missingImage': True, 'missingCommand': True}]}), pids=[process.pid])
        assert marker in observed
        assert Path(sys._base_executable).name.lower() in observed.lower()
        assert process.poll() is None
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_private_pointer_repair_keeps_exact_corrupt_bytes_as_data():
    from amplifier_web import application_generations as generations
    from tests.fixtures.manual_app_handoff_native import canonical_temp, token_user_default_owner
    with token_user_default_owner():
        root = Path(tempfile.mkdtemp(prefix='amplifier-binding-', dir=canonical_temp()))
        try:
            assert generations.binding_bytes(root) is None
            original = b'incomplete historical pointer\xff'
            generations.replace_binding(root, None, original)
            assert generations.binding_bytes(root) == original
            with pytest.raises(generations.BindingChanged):
                generations.replace_binding(root, b'changed', None)
            generations.replace_binding(root, original, None)
            assert generations.binding_bytes(root) is None
            generations.replace_binding(root, None, original)
            assert generations.binding_bytes(root) == original
        finally:
            shutil.rmtree(root)
