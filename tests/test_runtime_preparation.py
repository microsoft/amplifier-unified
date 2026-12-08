"""The native worker's immutable receipt describes its entire actual lifetime."""
import asyncio
import builtins
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from amplifier_web.runtime_preparation import preparation_scope
from amplifier_web.runtime_worker import Worker


def test_immutable_managed_worker_starts_by_file_without_host_namespace(tmp_path):
    """A qualified component environment has Foundation, not the host install."""
    import amplifier_foundation
    from amplifier_web import runtime_preparation

    (tmp_path / "runtime_preparation.py").write_bytes(Path(runtime_preparation.__file__).read_bytes())
    worker = tmp_path / "worker.py"
    worker.write_text('''\
import asyncio, importlib.abc, json, sys
from pathlib import Path
# Keep real Foundation dependencies, but forbid the host namespace even when
# the test environment also contains an installed host wheel. The independent
# component runtime does not provide that namespace during by-file startup.
class ComponentEnvironment(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "amplifier_web" or fullname.startswith("amplifier_web."):
            raise ModuleNotFoundError("No module named 'amplifier_web'", name=fullname)
sys.meta_path.insert(0, ComponentEnvironment())
sys.path.append(sys.argv[1])
assert "amplifier_web" not in sys.modules
from amplifier_foundation.modules import ModuleActivator, DependencyInstallationDenied
from runtime_preparation import preparation_scope
source = Path(__file__).parent / "module"
source.mkdir()
(source / "pyproject.toml").write_text('[project]\\nname="uninstalled-component"\\nversion="0.0.0"\\ndependencies=["never-resolve-this-fixture"]\\n')
async def main():
    with preparation_scope() as report:
        activator = ModuleActivator(cache_dir=source.parent / "cache", strict=True, refresh_dependencies=True)
        try:
            await activator.activate("tool-uninstalled-component", str(source))
        except DependencyInstallationDenied:
            print(json.dumps({"report": report, "installation_denied": True}))
        else:
            raise AssertionError("Immutable worker allowed dependency installation")
asyncio.run(main())
''')
    environment = {key: value for key, value in os.environ.items()
                   if key not in {"PYTHONPATH", "AMPLIFIER_CONSUMER_BUNDLE", "AMPLIFIER_CONSUMER_BUNDLE_SHA256"}}
    environment["AMPLIFIER_RUNTIME_IMMUTABLE"] = "1"
    dependency_root = str(Path(amplifier_foundation.__file__).parent.parent)
    completed = subprocess.run([sys.executable, "-B", "-S", str(worker), dependency_root],
                               cwd=tmp_path, env=environment, capture_output=True, text=True, timeout=30)
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == {"installation_denied": True, "report": {
        "runtimePreparation": {"version": 1, "immutable": True,
                               "dependencyInstallation": False,
                               "policy": "foundation-dependency-installation"}}}


def test_qualified_private_runtime_needs_no_packaged_source_policy(monkeypatch):
    """Older qualified environments keep install denial without new bundle APIs."""
    from amplifier_web.consumer_runtime import source_scope
    from amplifier_foundation.modules import DependencyInstallationDenied
    from amplifier_foundation.modules.install_policy import assert_installation_allowed

    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE", raising=False)
    monkeypatch.delenv("AMPLIFIER_CONSUMER_BUNDLE_SHA256", raising=False)
    original = builtins.__import__
    def imported(name, *args, **kwargs):
        if name == "amplifier_foundation.sources.policy":
            pytest.fail("Private qualified reuse consulted a packaged policy API")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", imported)
    with preparation_scope() as report, source_scope() as packaged:
        assert packaged is None
        assert report["runtimePreparation"]["dependencyInstallation"] is False
        assert "sourceResolution" not in report["runtimePreparation"]
        with pytest.raises(DependencyInstallationDenied):
            assert_installation_allowed(sys.executable)


@pytest.mark.parametrize("value", ["", "0"])
def test_default_preparation_does_not_require_policy_support(monkeypatch, value):
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", value)
    original = builtins.__import__
    def imported(name, *args, **kwargs):
        if name == "amplifier_foundation.modules":
            pytest.fail("Mutable startup must not acquire a new dependency")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", imported)
    with preparation_scope() as report:
        assert report == {}


@pytest.mark.parametrize("value", ["true", "false", "2"])
async def test_malformed_policy_refuses_before_reading_work(monkeypatch, value):
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", value)
    worker = Worker()
    with pytest.raises(ValueError, match="immutable-runtime"):
        await worker.run()
    assert worker.preparation_report == {}
    assert not worker.tasks


async def test_old_foundation_refuses_before_reading_work(monkeypatch):
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    original = builtins.__import__
    def imported(name, *args, **kwargs):
        if name == "amplifier_foundation.modules":
            raise ImportError("old Foundation")
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", imported)
    worker = Worker()
    with pytest.raises(RuntimeError, match="requires Foundation"):
        await worker.run()
    assert worker.preparation_report == {}
    assert not worker.tasks


async def test_real_policy_covers_root_child_lazy_activation_and_cleanup(tmp_path, monkeypatch):
    foundation = pytest.importorskip("amplifier_foundation.modules")
    if not hasattr(foundation, "dependency_installation_policy"):
        pytest.skip("Native runtime qualification requires compatible Foundation")
    monkeypatch.setenv("AMPLIFIER_RUNTIME_IMMUTABLE", "1")
    source = tmp_path / "source"
    source.mkdir()
    (source / "pyproject.toml").write_text(
        '[project]\nname="worker-policy-fixture"\nversion="0.0.0"\n'
        'dependencies=["must-never-resolve-worker-policy"]\n')
    activators = []
    observed = []
    def activator():
        return foundation.ModuleActivator(cache_dir=tmp_path / "cache",
                                          strict=True, refresh_dependencies=True)
    async def attempt(label):
        candidate = activator()
        with pytest.raises(foundation.DependencyInstallationDenied):
            await candidate.activate("tool-worker-policy-fixture", str(source))
        observed.append(label)
        return candidate
    def forbidden(*args, **kwargs):
        pytest.fail("Immutable activation reached a dependency installer")
    monkeypatch.setattr(subprocess, "run", forbidden)

    worker = Worker()
    async def read():
        await attempt("root")
        await asyncio.create_task(attempt("child"))
        # An activator created in a propagated thread keeps the policy after
        # the worker has finished, without relying on its environment flag.
        activators.append(await asyncio.to_thread(activator))
        worker.shutdown.set()
    async def cleanup():
        await attempt("cleanup")
    worker.read = read
    worker.session = SimpleNamespace(cleanup=cleanup)
    await asyncio.wait_for(worker.run(), 5)
    assert observed == ["root", "child", "cleanup"]
    assert worker.preparation_report == {"runtimePreparation": {
        "version": 1, "immutable": True, "dependencyInstallation": False,
        "policy": "foundation-dependency-installation"}}
    monkeypatch.delenv("AMPLIFIER_RUNTIME_IMMUTABLE")
    with pytest.raises(foundation.DependencyInstallationDenied):
        await activators[0].activate("tool-worker-policy-fixture", str(source))
