"""What ``conftest.py`` keeps away from the pytest process.

A shell that a running Amplifier Unified starts (a chat's shell tool, a worker)
inherits environment variables from that service. A person's shell can hold
environment variables with provider credentials. An installed Amplifier
Unified can keep its data in folders below the home folder. The product also
finds some folders through a lookup of the account by ID.

``conftest.py`` removes the variables in its two lists: when pytest loads it,
before each test and after each test. It sets four folder variables of the
product: to folders of the run when pytest loads it, and to folders of the test
for each test. Where Python has the ``pwd`` module, it changes that lookup
once, when pytest loads it; the home folder that the lookup gives is a folder
of the run, and of the test during a test. It does not change ``HOME``; its
first comment names the limits.

``TestInsideARun`` holds what is true inside every run of this suite. Its cases
must run in the order in which they are written, in one process. A case below
starts a second run that inherits made-up values for the variables of
the two lists and for two of the four folder variables, and requires the same
there.

Such a shell can also inherit ``AMPLIFIER_APP_GENERATION_EXEC``. The product
only writes that variable and never reads it, so ``conftest.py`` leaves it alone.
"""
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from amplifier_web import (
    runtime_preparation, session_files, setup, shared_state, terminal_cli, test_host_resources, update_sources, updates,
)
from amplifier_web.host import config

REPOSITORY = Path(__file__).resolve().parents[1]
# The lists are written out here, apart from the lists in conftest.py: a
# variable that someone takes out of conftest.py still has its case. Every
# value is made up.
SERVICE_FOLDERS = {
    'AMPLIFIER_SOURCE_STORE': 'source-store',
    'AMPLIFIER_CONSUMER_BUNDLE': 'consumer-payload',
    'AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH': 'capture',
    'AMPLIFIER_WEB_HOME': 'app-home',
    'AMPLIFIER_SESSION_STATE_HOME': 'ownership',
}
SERVICE_VALUES = {
    'AMPLIFIER_UNIFIED_RELEASE': '5e11e5e11e5e11e5e11e5e11e5e11e50',
    'AMPLIFIER_RUNTIME_IMMUTABLE': '1',
    'AMPLIFIER_CONSUMER_BUNDLE_SHA256': 'c' * 64,
    'AMPLIFIER_RUNTIME_CONTENT': '[]',
    'OPENAI_BASE_URL': 'http://127.0.0.1:9/made-up/v1',
    'INVOCATION_ID': 'feedfacefeedfacefeedfacefeedface',
}
CREDENTIALS = (
    'OPENAI_API_KEY', 'TYPESAFE_API_KEY', 'LOCAL_DECISIONS_API_KEY', 'AZURE_OPENAI_API_KEY',
    'CHAT_COMPLETIONS_API_KEY', 'ANTHROPIC_API_KEY', 'GOOGLE_API_KEY', 'GEMINI_API_KEY',
    'GITHUB_TOKEN', 'COPILOT_AGENT_TOKEN', 'COPILOT_GITHUB_TOKEN', 'GH_TOKEN',
)
# Four folder variables of the product: a folder of the run outside a test, a folder of the test inside one.
HOMES = ('AMPLIFIER_WEB_HOME', 'AMPLIFIER_HOME', 'AMPLIFIER_SESSION_STATE_HOME', 'AMPLIFIER_TERMINAL_HOME')
# A test must never get these from outside.
REMOVED = sorted({*SERVICE_FOLDERS, *SERVICE_VALUES, *CREDENTIALS} - set(HOMES))
# The product sets this one for its own process and does not take it back (host.session).
LEFT = 'AMPLIFIER_CONTEXT_INTELLIGENCE_BASE_PATH'


def variables():
    return {name: os.environ.get(name) for name in (*HOMES, *REMOVED)}


def product_folders():
    folders = [config.app_home(), session_files.amplifier_home(), shared_state.shared_state_home(),
               terminal_cli.root(), session_files.capture_sessions_dir(REPOSITORY)]
    # The product takes some folders from the account database. HOME and the variables do not move them.
    try:
        import pwd
        folders.append(pwd.getpwuid(os.getuid()).pw_dir)
    except (ImportError, KeyError):  # No pwd module on Windows, or no entry for this account.
        return folders
    if test_host_resources.identity():  # Linux with a machine ID: the account's test-resource authority.
        folders.append(test_host_resources.directory())
    return folders


# Module-level code runs when pytest collects this file: before every fixture,
# after conftest.py, and after the test modules that pytest collected earlier.
WHEN_PYTEST_IMPORTED_THIS_FILE = (variables(), product_folders())


@pytest.fixture(scope='module')
def between_two_tests():
    # pytest sets up a fixture with a wider scope between two tests: after the
    # end of the test before, and before the folders of the test that asks for it.
    seen = variables(), product_folders()
    os.environ[LEFT] = 'left by a fixture'
    return seen


def real(folder):
    # A temporary folder can be reached through a link or a short name.
    return Path(os.path.realpath(folder))


def below(folder, parent):
    return real(folder).is_relative_to(real(parent))


def outside_a_test(seen, session_home):
    found, folders = seen
    assert {name: found[name] for name in REMOVED} == dict.fromkeys(REMOVED)
    for name in HOMES:
        assert found[name] is not None and below(found[name], session_home), name
    for folder in folders:
        assert below(folder, session_home), folder


class TestInsideARun:
    def test_module_level_code_gets_no_outside_variable_and_folders_of_this_run(self, session_home):
        outside_a_test(WHEN_PYTEST_IMPORTED_THIS_FILE, session_home)
        assert session_home == real(session_home)  # No link and no short name in the run's folder.

    def test_a_test_gets_no_outside_variable_and_folders_of_its_own(self, tmp_path):
        found = variables()
        assert {name: found[name] for name in REMOVED} == dict.fromkeys(REMOVED)
        for name in HOMES:
            assert below(found[name], tmp_path), name
        for folder in product_folders():
            assert below(folder, tmp_path), folder
        home = Path(config.app_home())
        # The source store and the component generation come from that home alone.
        # An Amplifier Foundation without a shared source store names no store.
        store = update_sources.store_environment(home).get('AMPLIFIER_SOURCE_STORE')
        assert store is None or real(store) == real(home / 'source-store')
        assert updates.selected_release(home) is None
        assert updates.foundation_home(home) == home / 'foundation'
        with runtime_preparation.preparation_scope() as facts:
            assert facts == {}  # Not the immutable runtime of a worker.

    def test_every_credential_variable_of_the_product_has_its_case(self):
        # A new provider's variable must get into both lists.
        assert set(CREDENTIALS) == {name for names in setup.PROVIDER_ENV.values() for name in names}
        assert set(setup.COPILOT_ENV_ORDER) <= set(CREDENTIALS)

    def test_a_test_leaves_variables_set(self, monkeypatch):
        os.environ[CREDENTIALS[0]] = 'left by a test'
        # The product sets this one during a test. The test then changes it with
        # monkeypatch, and monkeypatch puts the product's value back when the test ends.
        os.environ[LEFT] = 'left by the product'
        monkeypatch.setenv(LEFT, 'set by a test')

    def test_what_runs_between_two_tests_gets_no_outside_variable_and_folders_of_this_run(
            self, between_two_tests, session_home):
        outside_a_test(between_two_tests, session_home)  # Not what the test before left.
        assert os.environ.get(LEFT) is None  # Not what the fixture left after it looked.

    def test_the_rest_of_the_account_entry_is_the_real_one(self, session_home, tmp_path):
        pwd = pytest.importorskip('pwd')  # Python has no pwd module on Windows.
        try:
            entry = pwd.getpwuid(os.getuid())
        except KeyError:
            pytest.skip('This account has no entry in the account database.')
        named = pwd.getpwnam(entry.pw_name)  # conftest.py changes the lookup by ID only.
        assert (*entry[:5], *entry[6:]) == (*named[:5], *named[6:])
        assert entry.pw_dir != named.pw_dir
        try:
            other = pwd.getpwuid(0 if os.getuid() else 1)
        except KeyError:  # This machine has no second account to look at.
            return
        # Another account keeps its home folder. Its entry is not compared with the
        # lookup by name: on macOS the two lookups give root different entries.
        assert not below(other.pw_dir, session_home) and not below(other.pw_dir, tmp_path)


def test_the_cases_above_pass_in_a_run_that_inherits_the_outside_variables(tmp_path, monkeypatch):
    service, temporary, linked = tmp_path / 'service', tmp_path / 'temporary', tmp_path / 'linked'
    temporary.mkdir()
    try:
        linked.symlink_to(temporary, target_is_directory=True)  # The temporary folder is reached through a link.
    except OSError:  # This account may not make links (Windows).
        linked = temporary
    inherited = {**SERVICE_VALUES, **{name: 'made-up-' + name.lower() for name in CREDENTIALS}}
    for name, folder in SERVICE_FOLDERS.items():
        (service / folder).mkdir(parents=True)
        inherited[name] = str(service / folder)
    # This run can have options of its own. They are not for the second run.
    monkeypatch.setenv('PYTEST_ADDOPTS', '-k no_case_has_this_name')
    environment = {name: value for name, value in os.environ.items() if name != 'PYTEST_ADDOPTS'}
    environment.update(inherited, TMPDIR=str(linked), TEMP=str(linked), TMP=str(linked))
    done = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider',
         '--basetemp', str(tmp_path / 'run'), f'{Path(__file__).resolve()}::TestInsideARun'],
        cwd=REPOSITORY, env=environment, capture_output=True, text=True, timeout=300)
    assert done.returncode == 0, done.stdout + done.stderr
    # The second run put nothing into a folder of the made-up service.
    assert sorted(service.rglob('*')) == sorted(service / folder for folder in SERVICE_FOLDERS.values())
    # It removed its own folder for the product's folders when it ended.
    assert list(temporary.glob('amplifier-unified-tests-*')) == []


def test_settings_writers_require_isolation_when_conftest_is_disabled(tmp_path):
    # Run the real writers against a made-up inherited home. Missing conftest
    # must refuse fixture setup, before any writer can replace its settings.
    selected = (
        'test_update_sequence.py::test_app_is_checked_before_any_component_inventory[update]',
        'test_updates_cache.py::test_only_verified_existing_cache_artifacts_are_eligible',
        'test_manual_app_handoff.py::test_historical_completed_repair_is_not_opened_by_new_host',
        'test_update_diagnostics.py::test_real_freeze_mismatch_reaches_install_error_and_sanitized_report',
    )
    # No credentials, service selection or pytest options from the caller.
    environment = {name: os.environ[name] for name in (
        'PATH', 'SystemRoot', 'SYSTEMROOT', 'WINDIR', 'COMSPEC', 'PATHEXT',
    ) if name in os.environ}
    for name in HOMES:
        folder = tmp_path / name.lower()
        folder.mkdir()
        environment[name] = str(folder)
    account, temporary = tmp_path / 'account', tmp_path / 'temporary'
    account.mkdir()
    temporary.mkdir()
    environment.update(HOME=str(account), USERPROFILE=str(account),
                       TMPDIR=str(temporary), TEMP=str(temporary), TMP=str(temporary),
                       PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTHONDONTWRITEBYTECODE='1')
    settings = Path(environment['AMPLIFIER_HOME']) / 'settings.yaml'
    original = b'config:\n  fixture_sentinel: preserve this inherited configuration\n'
    settings.write_bytes(original)
    before = settings.stat()
    junit = tmp_path / 'no-conftest.xml'
    done = subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '--noconftest', '-p', 'no:cacheprovider',
         '-p', 'pytest_asyncio.plugin', '--basetemp', str(tmp_path / 'run'),
         '--junitxml', str(junit), *(str(REPOSITORY / 'tests' / name) for name in selected)],
        cwd=REPOSITORY, env=environment, capture_output=True, text=True, timeout=120)
    assert settings.read_bytes() == original
    after = settings.stat()
    for field in ('st_dev', 'st_ino', 'st_mode', 'st_size', 'st_mtime_ns'):
        assert getattr(after, field) == getattr(before, field), field
    assert done.returncode == pytest.ExitCode.TESTS_FAILED, done.stdout + done.stderr
    cases = list(ET.parse(junit).iter('testcase'))
    assert [case.get('name') for case in cases] == [name.split('::')[1] for name in selected]
    for case in cases:
        error = case.find('error')
        assert error is not None, done.stdout + done.stderr
        assert "fixture 'isolated_shared_session_files' not found" in error.text, error.text
