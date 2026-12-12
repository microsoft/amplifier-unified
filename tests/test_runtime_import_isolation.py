"""Exercise direct-script imports in a wheel-like host/runtime layout."""
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import textwrap

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "amplifier_web"


def test_apply_settings_does_not_require_server_dependencies():
    import amplifier_foundation

    # Use a fresh interpreter so a server module imported by another test cannot
    # mask an accidental dependency. Workers intentionally do not install aiohttp.
    runner = textwrap.dedent("""
        import importlib.util, sys
        from types import SimpleNamespace
        sys.path.insert(0, sys.argv[1])
        sys.path.insert(0, sys.argv[2])
        # Initialize the selected producer before simulating an older API.
        # New Foundation versions export these classes during their own import;
        # this check concerns the app's dependency-preparation import boundary.
        import amplifier_foundation.session as native_session
        from amplifier_foundation import Bundle
        for name in ('ActivationGate', 'NativeTranscriptGuard', 'NativeTranscriptConflict'):
            if hasattr(native_session, name):
                delattr(native_session, name)
        if hasattr(native_session.SharedSessionStore, 'acquire_async'):
            delattr(native_session.SharedSessionStore, 'acquire_async')
        sys.modules['aiohttp'] = None
        # Dependency preparation must remain importable in a retained worker
        # before an included update installs the execution-only session APIs.
        sys.modules['amplifier_foundation.session.activation'] = None
        sys.modules['amplifier_foundation.session.transcript_guard'] = None
        assert importlib.util.find_spec('aiohttp') is None
        from amplifier_web.host.session import _apply_settings, prepare_dependencies
        assert callable(prepare_dependencies)
        config = SimpleNamespace(settings={}, providers=[])
        ordinary = Bundle(name="ordinary-fixture")
        assert _apply_settings(ordinary, config).tools == []
        configured = Bundle(
            name="retired-controller-fixture", tools=[{'module': 'tool-ui-use'}, {'module': 'tool-computer-use'}],
            providers=[], hooks=[], session={}, agents={},
        )
        result = _apply_settings(configured, config)
        assert result.tools == configured.tools == []
        assert all('config' not in row for row in result.tools)
        assert sys.modules['aiohttp'] is None
        assert sys.modules['amplifier_foundation.session.transcript_guard'] is None
        assert 'amplifier_web.ui_use' not in sys.modules
        assert 'amplifier_web.device_connections' not in sys.modules
    """)
    result = subprocess.run(
        [sys.executable, '-I', '-c', runner, str(PACKAGE.parent),
         str(Path(amplifier_foundation.__file__).resolve().parent.parent)],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr + result.stdout


@pytest.mark.parametrize("entrypoint,refresh,packaged,preloaded", [
    ("update_probe.py", False, False, False),
    ("update_probe.py", True, False, False),
    ("runtime_worker.py", False, False, False),
    pytest.param("runtime_worker.py", False, True, False, id="retained-package"),
    pytest.param("runtime_worker.py", False, True, True, id="foreign-package-already-loaded"),
])
def test_worker_scripts_do_not_expose_host_site_packages(tmp_path, entrypoint, refresh, packaged, preloaded):
    outer = tmp_path / "host-site-packages"
    package = outer / "amplifier_web"
    package.mkdir(parents=True)
    runtime = tmp_path / "runtime-site-packages"
    runtime.mkdir()
    # The runtime owns Foundation; the isolated script may check its required
    # session APIs without making the host site-packages directory visible.
    foundation = runtime / "amplifier_foundation" / "session"
    foundation.mkdir(parents=True)
    (foundation.parent / "__init__.py").write_text("")
    (foundation / "__init__.py").write_text("")
    (foundation / "history.py").write_text("class SessionHistoryStore: pass\n")
    (foundation / "jsonl.py").write_text("class TranscriptIndex: pass\n")
    (foundation / "activation.py").write_text("class ActivationGate: pass\n")
    (foundation / "shared_state.py").write_text(
        "class SharedSessionStore:\n async def acquire_async(self, **kwargs): pass\n"
    )
    (foundation / "transcript_guard.py").write_text(
        "class NativeTranscriptGuard: pass\nclass NativeTranscriptConflict(RuntimeError): pass\n"
    )
    for name in (entrypoint, "runtime_protocol.py", "shell_tool_containment.py", "message_delivery.py", "response_completion.py", "ownership.py", "__init__.py", "runtime_bootstrap.py", "runtime_preparation.py", "update_diagnostics.py", "runtime_qualification.py", "runtime_environment.py"):
        if (PACKAGE / name).exists():
            shutil.copy2(PACKAGE / name, package / name)
    shutil.copytree(PACKAGE.parent / "amplifier_operations", outer / "amplifier_operations")
    shutil.copytree(PACKAGE.parent / "amplifier_kernels", outer / "amplifier_kernels")
    (outer / "host_only_dependency.py").write_text("HOST_ONLY = True\n")
    metadata = outer / "amplifier_bundle_context_intelligence-0.1.3.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: amplifier-bundle-context-intelligence\nVersion: 0.1.3\n"
    )
    (outer / "runtime_dependency.py").write_text("SOURCE = 'host'\n")
    (runtime / "runtime_dependency.py").write_text("SOURCE = 'runtime'\n")
    checks = textwrap.dedent("""
        import importlib.util
        import importlib.metadata
        import runtime_dependency
        assert importlib.util.find_spec("host_only_dependency") is None, "host imports leaked"
        assert runtime_dependency.SOURCE == "runtime", "host shadows runtime dependency"
        try:
            importlib.metadata.distribution("amplifier-bundle-context-intelligence")
        except importlib.metadata.PackageNotFoundError:
            pass
        else:
            raise AssertionError("host distribution metadata leaked")
    """)
    if packaged:
        # A paused packaged worker keeps its old interpreter and dependencies,
        # whose site-packages also contain the previous application. The new
        # worker script must bind its own app before the packaged policy imports
        # consumer_runtime. The real startup/preparation entry uses fixture
        # dependency policy and payload loaders; no model or installer runs.
        (foundation.parent / "modules.py").write_text(textwrap.dedent("""
            from contextlib import contextmanager
            active = False
            class DependencyInstallationDenied(Exception): pass
            @contextmanager
            def dependency_installation_policy(allowed):
                global active
                assert allowed is False
                active = True
                try:
                    yield
                finally:
                    active = False
        """))
        scope = textwrap.dedent("""
            from contextlib import contextmanager
            from types import SimpleNamespace
            import os
            @contextmanager
            def source_scope():
                from amplifier_foundation import modules
                assert modules.active
                yield SimpleNamespace(sha256=os.environ['AMPLIFIER_CONSUMER_BUNDLE_SHA256'],
                                      sources=(), content=())
        """)
        (package / "consumer_runtime.py").write_text(checks + scope)
        old_package = runtime / "amplifier_web"
        old_package.mkdir()
        (old_package / "__init__.py").write_text("VERSION = 'retained-app'\n")
        (old_package / "consumer_runtime.py").write_text(scope)
    (package / "host").mkdir()
    (package / "host" / "__init__.py").write_text("")
    (package / "host" / "session.py").write_text(
        checks + textwrap.dedent("""
        async def prepare_dependencies(*args, **kwargs):
            import sys
            assert not any(name.startswith("amplifier_module_loop_live") for name in sys.modules)
        class Session:
            async def cleanup(self): pass
        async def prepare_manager(*args, **kwargs):
            return Session(), None, {"standalone": True, "providers": ["test"]}
        """)
    )
    (package / "host" / "config.py").write_text(
        checks + "\nprint('ISOLATED', flush=True)\nraise SystemExit(0)\n"
    )
    # -I -S exclude the checkout, ambient PYTHONPATH and pytest's own venv.
    # Add only the runtime's
    # dependency path and the script directory, never the host site-packages root.
    runner = textwrap.dedent("""
        import asyncio, os, runpy, sys
        from pathlib import Path
        script = Path(sys.argv[1])
        sys.path.insert(0, sys.argv[2])
        sys.path.insert(0, str(script.parent))
        refresh = sys.argv[3] == "refresh"
        packaged, preloaded = sys.argv[4:6]
        if packaged == "yes":
            os.environ.update(AMPLIFIER_RUNTIME_IMMUTABLE="1",
                AMPLIFIER_CONSUMER_BUNDLE=sys.argv[2],
                AMPLIFIER_CONSUMER_BUNDLE_SHA256="a" * 64)
        else:
            for key in ("AMPLIFIER_RUNTIME_IMMUTABLE", "AMPLIFIER_CONSUMER_BUNDLE",
                        "AMPLIFIER_CONSUMER_BUNDLE_SHA256"):
                os.environ.pop(key, None)
        sys.argv = [str(script), "/unused", "anchors"] + (["--refresh-dependencies"] if refresh else [])
        if script.name == "update_probe.py":
            runpy.run_path(str(script), run_name="__main__")
        else:
            namespace = runpy.run_path(str(script), run_name="worker_test")
            worker = namespace["Worker"]()
            # Construction precedes the process-identity handshake and app
            # bootstrap. It must use only direct sibling/stdlib imports here.
            assert "amplifier_web" not in sys.modules
            worker.start.__func__.__globals__["publish"] = lambda event: print(event)
            async def start():
                if packaged == "yes":
                    assert worker.preparation_report == {"runtimePreparation": {
                        "version": 1, "immutable": True, "dependencyInstallation": False,
                        "policy": "foundation-dependency-installation",
                        "sourceResolution": "packaged", "bundleSha256": "a" * 64,
                        "sourceCount": 0}}
                await worker.start({"id": "test"}, raise_errors=True)
            # Exercise the production bootstrap/policy order, before any work,
            # without starting a model or opening conversation state.
            worker._run = start
            if preloaded == "yes":
                import amplifier_web
                assert amplifier_web.VERSION == "retained-app"
                before = set(sys.modules)
                try:
                    asyncio.run(worker.run())
                except ImportError as error:
                    assert str(error) == "A different amplifier_web package is already loaded"
                else:
                    raise AssertionError("Already-loaded foreign app was accepted")
                assert sys.modules["amplifier_web"] is amplifier_web
                assert worker.preparation_report == {}
                assert "amplifier_web.consumer_runtime" not in sys.modules
                assert "amplifier_foundation.modules" not in sys.modules
                assert not (set(sys.modules) - before) & {"amplifier_operations", "amplifier_kernels"}
                print("PRELOADED_REFUSED")
            else:
                asyncio.run(worker.run())
    """)
    retained = {path.relative_to(runtime): path.read_bytes()
                for path in runtime.rglob("*") if path.is_file()}
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", runner, str(package / entrypoint), str(runtime),
         "refresh" if refresh else "ordinary", "yes" if packaged else "no", "yes" if preloaded else "no"],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert {path.relative_to(runtime): path.read_bytes()
            for path in runtime.rglob("*") if path.is_file()} == retained
    if entrypoint == "update_probe.py":
        assert '"ok": true' in result.stdout, result.stdout
        if refresh:
            assert '"dependenciesPrepared": true' in result.stdout
            assert '"standalone"' not in result.stdout and '"providersPresent"' not in result.stdout
    elif preloaded:
        assert "PRELOADED_REFUSED" in result.stdout, result.stdout
        assert "ISOLATED" not in result.stdout, result.stdout
    else:
        assert "ISOLATED" in result.stdout, result.stdout


@pytest.fixture(scope="module")
def installed_app(tmp_path_factory):
    """Use a real non-editable wheel, not the checkout's import path."""
    root = tmp_path_factory.mktemp("installed-app")
    wheel_dir = root / "wheels"
    uv = shutil.which("uv")
    assert uv is not None, "Installed-wheel isolation checks require uv"
    command = [uv, "build", "--wheel", "--out-dir", str(wheel_dir)]
    contract_path = os.environ.get("AMPLIFIER_TEST_CONTRACT")
    if contract_path:
        contract = json.loads(Path(contract_path).read_text())
        configured = contract.get("pythonBuild", {}).get("command")
        if configured is not None:
            # Use the host's prepared backend environment and isolation choice.
            # Only the output directory belongs to this fixture. A malformed
            # contract or failed build must fail, never trigger another builder.
            command = shlex.split(configured)
            command[command.index("--outdir") + 1] = str(wheel_dir)
    subprocess.run(
        command,
        cwd=PACKAGE.parent, check=True, capture_output=True, text=True, timeout=60,
    )
    wheels = list(wheel_dir.glob("*.whl"))
    assert len(wheels) == 1
    host = root / "host"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(host)], check=True)
    python = host / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    subprocess.run(
        [uv, "pip", "install", "--python", str(python), "--no-deps", str(wheels[0])],
        check=True, capture_output=True, text=True, timeout=60,
    )
    result = subprocess.run(
        [str(python), "-I", "-c", "import amplifier_web; print(amplifier_web.__file__)"],
        check=True, capture_output=True, text=True,
    )
    site = Path(result.stdout.strip()).parent.parent
    (site / "host_only_dependency.py").write_text("HOST_ONLY = True\n")
    return root, site


def run_bootstrap_check(installed_app, code):
    root, site = installed_app
    runner = """
import importlib.util, sys
from pathlib import Path
site = Path(sys.argv[1])
spec = importlib.util.spec_from_file_location("bootstrap_check", site / "amplifier_web/runtime_bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)
paths = list(sys.path)
"""
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-c", textwrap.dedent(runner) + textwrap.dedent(code), str(site)],
        cwd=root, capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_installed_shell_containment_is_a_stdlib_only_worker_sibling(installed_app):
    run_bootstrap_check(installed_app, """
spec = importlib.util.spec_from_file_location(
    "shell_tool_containment", site / "amplifier_web/shell_tool_containment.py")
containment = importlib.util.module_from_spec(spec)
spec.loader.exec_module(containment)
assert containment.install() == {
    "module": "amplifier_module_tool_bash", "importHook": True, "loaded": None}
assert "amplifier_web" not in sys.modules
assert importlib.util.find_spec("aiohttp") is None
assert importlib.util.find_spec("amplifier_foundation") is None
assert sys.path == paths
""")


@pytest.mark.parametrize("preloaded_web", [False, True])
def test_installed_worker_collaboration_imports_preserve_isolation(installed_app, preloaded_web):
    preload = """
spec = importlib.util.spec_from_file_location("amplifier_web", site / "amplifier_web/__init__.py",
                                           submodule_search_locations=[str(site / "amplifier_web")])
web = importlib.util.module_from_spec(spec)
sys.modules["amplifier_web"] = web
spec.loader.exec_module(web)
""" if preloaded_web else ""
    run_bootstrap_check(installed_app, preload + """
import importlib.metadata
from types import SimpleNamespace
web = bootstrap.bootstrap_app_package()
assert bootstrap.bootstrap_app_package() is web
from amplifier_web.collaboration_input import checkpoint_anchors, admit, steer
from amplifier_operations.coordination import fingerprint
import amplifier_operations
import amplifier_kernels
from amplifier_web.computation import KERNEL_TRANSPORT, Kernels, tool_schema
assert callable(Kernels) and 'execute' in tool_schema()['properties']['action']['enum']
assert KERNEL_TRANSPORT.get() is False
token = KERNEL_TRANSPORT.set(True)
assert KERNEL_TRANSPORT.get() is True
KERNEL_TRANSPORT.reset(token)
assert checkpoint_anchors([], SimpleNamespace(generation=None)) == []
assert callable(admit) and callable(steer) and callable(fingerprint)
assert Path(web.__file__).resolve() == site / "amplifier_web/__init__.py"
assert Path(amplifier_operations.__file__).resolve() == site / "amplifier_operations/__init__.py"
assert Path(amplifier_kernels.__file__).resolve() == site / "amplifier_kernels/__init__.py"
assert sys.path == paths and str(site) not in sys.path
assert importlib.util.find_spec("host_only_dependency") is None
try:
    importlib.metadata.distribution("amplifier-unified")
except importlib.metadata.PackageNotFoundError:
    pass
else:
    raise AssertionError("host metadata leaked")
""")


def test_installed_voice_alignment_does_not_require_history_dependencies(installed_app):
    run_bootstrap_check(installed_app, """
import copy, json
runtime_paths = list(sys.path)
bootstrap.bootstrap_app_package()
from amplifier_web.native_message_projection import display_message
from amplifier_web.voice_input_projection import PREFIX, START, END, align
raw_text = PREFIX + START + json.dumps([]) + END + "yes"
native = {"role": "user", "content": raw_text, "metadata": {
    "amplifier_input": {"version": 1, "kind": "user", "source": "user",
                        "id": "voice:call-one:delegation-one"}}}
original = copy.deepcopy(native)
session = {"id": "chat", "nativeIdentity": "native-root"}
old = display_message(native, 2, session, include_internal=True)
incoming = display_message(native, 2, session)
session["messages"] = [old]
current, projected = align(session, [incoming])
assert current == projected == [incoming]
assert current[0]["id"] == old["id"] and current[0]["text"] == "yes"
assert current[0]["nativeIndex"] == 2 and old["text"] == raw_text
first = {"id": "first", "role": "user", "text": "yes", "voiceId": "call-one"}
second = {**first, "id": "second", "voiceInputId": "voice:call-one:delegation-one"}
session["messages"] = [first, second]
current, projected = align(session, [incoming])
assert current[0] == first and "nativeMessageId" not in current[0]
assert current[1] == {**second, "nativeMessageId": incoming["id"]}
assert projected == [{**second, "nativeMessageId": incoming["id"], "nativeIndex": 2}]
assert native == original and session["messages"] == [first, second]
assert all(name not in sys.modules for name in (
    "amplifier_web.automatic_history", "amplifier_web.session_store",
    "amplifier_web.session_files", "amplifier_web.host.config",
    "amplifier_web.host.storage", "amplifier_foundation"))
assert importlib.util.find_spec("amplifier_foundation") is None
assert importlib.util.find_spec("filelock") is None
assert importlib.util.find_spec("host_only_dependency") is None
assert str(site) not in sys.path and sys.path == runtime_paths
""")


@pytest.mark.parametrize("name", ["amplifier_web", "amplifier_operations", "amplifier_kernels"])
def test_bootstrap_rejects_wrong_origin_before_loading(installed_app, name):
    run_bootstrap_check(installed_app, f"""
from types import ModuleType
foreign = ModuleType({name!r})
foreign.__file__ = str(site / "foreign/__init__.py")
sys.modules[{name!r}] = foreign
before = set(sys.modules)
try:
    bootstrap.bootstrap_app_package()
except ImportError as exc:
    assert {name!r} in str(exc)
else:
    raise AssertionError("wrong-origin package accepted")
assert sys.modules[{name!r}] is foreign
assert not (set(sys.modules) - before) & {{"amplifier_web", "amplifier_operations", "amplifier_kernels"}}
assert sys.path == paths
""")


def test_installed_checkpoint_projection_does_not_require_history_dependencies(installed_app):
    run_bootstrap_check(installed_app, """
import asyncio
from types import SimpleNamespace
runtime_paths = list(sys.path)
bootstrap.bootstrap_app_package()
assert importlib.util.find_spec("amplifier_workspace_metadata") is None
assert importlib.util.find_spec("host_only_dependency") is None
from amplifier_web.runtime_worker import Worker
from amplifier_operations.coordination import fingerprint
rows = [{"role": "user", "content": "Input",
         "metadata": {"amplifier_input": {"version": 1, "kind": "user", "id": "input-1"}}},
        {"role": "assistant", "content": [
            {"type": "text", "text": "First "}, {"type": "text", "text": "second"}]}]
calls = []
async def checkpoint(*args, **kwargs):
    calls.append((args, kwargs))
    return rows
capabilities = {"live.checkpoint": checkpoint}
coordinator = SimpleNamespace(session_id="native-root", get_capability=capabilities.get,
    register_capability=lambda name, value: capabilities.__setitem__(name, value))
worker = Worker()
worker.session = SimpleNamespace(coordinator=coordinator)
worker.runtime = SimpleNamespace(generation={"id": "generation"})
worker.install_collaboration_checkpoint(coordinator)
result = asyncio.run(capabilities["live.checkpoint"](transcript_required=True))
assert result is rows and calls == [((), {"transcript_required": True})]
from amplifier_web.native_message_projection import display_identity
assert worker.collaboration_terminal == {
    "messageId": display_identity({"id": "native-root"}, 1, "assistant", "First \\nsecond"),
    "nativeIndex": 1, "rootSessionId": "native-root", "generationId": "generation",
    "nativeText": "First \\nsecond", "textDigest": fingerprint("First second")}
from amplifier_web.collaboration_input import checkpoint_anchors
peer_runtime = SimpleNamespace(session_id="native-root",
    generation={"id": "generation", "input_ids": ["input-1"]})
assert checkpoint_anchors(rows, peer_runtime) == [{
    "messageId": worker.collaboration_terminal["messageId"],
    "nativeIndex": 1, "generationId": "generation"}]
assert all(name not in sys.modules for name in (
    "amplifier_web.automatic_history", "amplifier_web.session_store",
    "amplifier_web.host.config", "amplifier_web.host.storage",
    "amplifier_foundation", "amplifier_workspace_metadata"))
assert importlib.util.find_spec("amplifier_foundation") is None
assert importlib.util.find_spec("amplifier_workspace_metadata") is None
assert importlib.util.find_spec("host_only_dependency") is None
assert importlib.util.find_spec("aiohttp") is None
assert str(site) not in sys.path and sys.path == runtime_paths
""")


@pytest.mark.parametrize("name", ["amplifier_web", "amplifier_operations", "amplifier_kernels"])
def test_bootstrap_rejects_blocked_module_entries(installed_app, name):
    run_bootstrap_check(installed_app, f"""
sys.modules[{name!r}] = None
before = set(sys.modules)
try:
    bootstrap.bootstrap_app_package()
except ImportError as exc:
    assert {name!r} in str(exc)
else:
    raise AssertionError("blocked module entry accepted")
assert sys.modules[{name!r}] is None
assert not (set(sys.modules) - before) & {{"amplifier_web", "amplifier_operations", "amplifier_kernels"}}
assert sys.path == paths
""")


@pytest.mark.parametrize("preloaded_web", [False, True])
def test_bootstrap_cleans_new_packages_when_initialization_fails(tmp_path, preloaded_web):
    site = tmp_path / "host"
    shutil.copytree(PACKAGE, site / "amplifier_web")
    operations = site / "amplifier_operations"
    operations.mkdir()
    (operations / "__init__.py").write_text("from . import partial\nraise RuntimeError('fixture failure')\n")
    (operations / "partial.py").write_text("")
    preload = """
spec = importlib.util.spec_from_file_location("amplifier_web", site / "amplifier_web/__init__.py",
                                           submodule_search_locations=[str(site / "amplifier_web")])
web = importlib.util.module_from_spec(spec)
sys.modules["amplifier_web"] = web
spec.loader.exec_module(web)
""" if preloaded_web else ""
    run_bootstrap_check((tmp_path, site), preload + """
before = set(sys.modules)
try:
    bootstrap.bootstrap_app_package()
except RuntimeError as exc:
    assert str(exc) == "fixture failure"
else:
    raise AssertionError("initialization failure swallowed")
assert not any(name == package or name.startswith(package + ".")
               for name in set(sys.modules) - before
               for package in ("amplifier_web", "amplifier_operations"))
assert before <= set(sys.modules)
assert sys.path == paths
""")
