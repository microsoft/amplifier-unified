import copy
import json
from types import SimpleNamespace

import pytest

from amplifier_web import decision_accounts as accounts
from amplifier_web.module_failures import ConfiguredModuleError
from amplifier_web.provider_environment import credential_bindings, rebind_provider_credentials
from amplifier_web.provider_isolation import ProviderIsolation
from amplifier_web.runtime_controls import public_config
from test_runtime_controls import managed_module_source


DEFINITIONS = {"provider-fixture": "hooks-fixture-decisions"}
SOURCE = "git+https://example.test/fixture@exact"
REAL_CATALOGS = accounts.catalogs


def account(name="one", *, enabled=True, key="synthetic-secret-one"):
    return {"module": "provider-fixture", "instance_id": name, "source": SOURCE,
            "config": {"api_key": key, "decisions": {"enabled": enabled,
                "backends": {name: {"enabled": True, "model": "test"}}}}}


@pytest.fixture(autouse=True)
def definitions(monkeypatch):
    monkeypatch.setattr(accounts, "catalogs", lambda: DEFINITIONS)


@pytest.fixture
def real_catalogs(definitions, monkeypatch):
    monkeypatch.setattr(accounts, "catalogs", REAL_CATALOGS)


def project(plan, *, sources=None):
    return accounts.DecisionAccounts(plan, ProviderIsolation(),
        lambda module, source: (sources or {}).get(module, source))


def fixture_plan():
    return {"session": {"orchestrator": {"module": "loop-streaming"}},
            "providers": [{"module": "provider-ordinary", "config": {"api_key": "ordinary-secret"}},
                          account(), account("two", key="synthetic-secret-two")],
            "hooks": [{"module": "hooks-logging"}],
            "agents": {"worker": {"providers": [account("child", key="child-secret")]}}}


def test_runtime_projection_roundtrips_without_persisting_secrets_or_tokens():
    original = fixture_plan()
    adapter = project(original)
    assert [row["module"] for row in adapter.plan["providers"]] == ["provider-ordinary"]
    assert len(adapter.expected) == 2
    assert adapter.plan["agents"] == original["agents"]  # Child binds in its own host.
    assert accounts.logical_plan(adapter.plan) == original
    snapshot = credential_bindings(adapter.plan)
    text = json.dumps(snapshot)
    assert "secret" not in text and "binding_id" not in text and "_decision_" not in text
    rebound, bound = rebind_provider_credentials(snapshot, original)
    assert bound and rebound == original
    assert "_decision_" not in json.dumps(public_config(adapter.plan))
    assert original == fixture_plan()


@pytest.mark.parametrize("selection", ["none", ["worker"]])
def test_logical_plan_preserves_child_inheritance_selectors(selection):
    overlay = {"agents": selection}
    before = copy.deepcopy(overlay)
    result = accounts.logical_plan(overlay)
    assert result == overlay == before
    assert result is not overlay


def test_nested_agent_projection_still_validates_exact_binding():
    child = project(fixture_plan()).plan
    nested = {"agents": {"child": child}}
    assert accounts.logical_plan(nested)["agents"]["child"] == fixture_plan()
    child["hooks"][1]["config"][accounts.ENVELOPE]["binding_id"] = "forged"
    with pytest.raises(ValueError, match="binding"):
        accounts.logical_plan(nested)


@pytest.mark.parametrize("change", ["source", "instance", "module", "missing", "disabled", "duplicate"])
def test_saved_projected_account_cannot_borrow_another_authorized_identity(change):
    original = fixture_plan()
    saved = credential_bindings(project(original).plan)
    authorized = copy.deepcopy(original)
    row = authorized["providers"][1]
    if change == "source": row["source"] += "-other"
    elif change == "instance": row["instance_id"] = "other"
    elif change == "module": row["module"] = "provider-other"
    elif change == "missing": authorized["providers"].remove(row)
    elif change == "disabled": row["enabled"] = False
    else: authorized["providers"].append(copy.deepcopy(row))
    with pytest.raises(ValueError, match="authorized host credential"):
        rebind_provider_credentials(saved, authorized)


@pytest.mark.parametrize("change", ["hook", "source", "binding", "credentials", "duplicate"])
def test_forged_projection_rejected_before_credential_rebinding(change):
    adapter = project(fixture_plan())
    forged = copy.deepcopy(adapter.plan)
    row = forged["hooks"][1]
    if change == "hook": row["module"] = "hooks-other"
    elif change == "source": row["source"] = "git+https://untrusted.test/other"
    elif change == "binding": row["config"][accounts.ENVELOPE]["binding_id"] = "unrecognized"
    elif change == "credentials": row["config"]["api_key"] = "different-secret"
    else: forged["hooks"].append(copy.deepcopy(row))
    with pytest.raises(ValueError):
        rebind_provider_credentials(forged, fixture_plan())


def test_optional_disabled_account_is_saved_without_a_runtime_mount():
    plan = {"providers": [account(enabled=False)], "hooks": []}
    adapter = project(plan)
    assert adapter.plan["providers"] == [] and adapter.plan["hooks"] == []
    assert not adapter.expected and not adapter.failures
    restored = accounts.logical_plan(adapter.plan)
    assert restored["providers"] == plan["providers"]
    adapter.require_complete()


def test_environment_binding_and_effective_source_survive_a_new_projection():
    logical = {"providers": [account(key="${EXACT_DECISION_KEY}")], "hooks": [], "session": {}}
    accounts.bind_sources(logical, {"provider-fixture": SOURCE + "-selected"})
    snapshot = credential_bindings(project(logical).plan)
    assert snapshot == logical and snapshot["providers"][0]["config"]["api_key"] == "${EXACT_DECISION_KEY}"
    rebound, bound = rebind_provider_credentials(snapshot, logical)
    assert bound and rebound == logical
    new_projection = project(rebound)
    assert set(new_projection.expected).isdisjoint(project(logical).expected)
    assert next(iter(new_projection.expected.values()))[1]["source"] == SOURCE + "-selected"


@pytest.mark.parametrize("chat_enabled", [None, True, False, 0])
def test_only_metadata_declared_false_condition_projects_a_mixed_account(chat_enabled):
    row = account()
    if chat_enabled is not None:
        row["config"]["chat_enabled"] = chat_enabled
    definition = {"provider-fixture": {"module": "hooks-fixture-decisions", "when": {"chat_enabled": False}}}
    adapter = accounts.DecisionAccounts({"providers": [row]}, ProviderIsolation(),
                                        lambda module, source: source, definitions=definition)
    assert bool(adapter.expected) is (chat_enabled is False)
    assert (adapter.plan["providers"] == []) is (chat_enabled is False)
    assert accounts.logical_plan(adapter.plan, definitions=definition)["providers"] == [row]


def test_conflicting_hook_source_and_duplicate_accounts_fail_before_mount():
    with pytest.raises(ValueError, match="source differs"):
        project({"providers": [account()]}, sources={"hooks-fixture-decisions": SOURCE + "-other"})
    with pytest.raises(ValueError, match="Duplicate logical"):
        project({"providers": [account(), account()]})


def test_preflight_failure_is_retained_without_interpreting_invalid_config_or_mounting():
    row = account()
    row["config"] = "invalid-configuration"
    isolation = ProviderIsolation()
    failure = isolation.record(row, "provider_configuration_failed", error=ValueError("synthetic-secret"))
    adapter = accounts.DecisionAccounts({"providers": [row]}, isolation, lambda module, source: source)
    assert adapter.failures == [failure] and not adapter.expected
    assert adapter.plan["providers"] == [] and adapter.plan["hooks"] == []
    assert accounts.logical_plan(adapter.plan)["providers"] == [row]
    assert "synthetic-secret" not in repr(adapter.failures)
    adapter.require_complete()


async def callback(adapter):
    values = {}
    await adapter.before_initialize(SimpleNamespace(coordinator=SimpleNamespace(
        register_capability=lambda key, value: values.__setitem__(key, value))))
    return values["decision.account_lifecycle"]


@pytest.mark.asyncio
async def test_exact_receipts_keep_safe_unavailable_distinct_from_unfinished_mount():
    adapter = project(fixture_plan())
    report = await callback(adapter)
    first, second = list(adapter.expected)
    await report(first, "hooks-fixture-decisions", "ready")
    with pytest.raises(ConfiguredModuleError): adapter.require_complete()
    assert await report(second, "hooks-fixture-decisions", "unavailable", ValueError("synthetic-secret")) is True
    adapter.require_complete()
    assert [row["instance_id"] for row in adapter.failures] == ["two"]
    assert "synthetic-secret" not in repr(adapter.failures)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["unsafe", "cancelled", "unknown", "duplicate", "wrong-binding"])
async def test_unsafe_or_untrusted_receipt_never_allows_initialization(outcome):
    adapter = project({"providers": [account()]})
    report = await callback(adapter)
    binding = next(iter(adapter.expected))
    if outcome in {"unsafe", "cancelled"}:
        await report(binding, "hooks-fixture-decisions", outcome)
    else:
        if outcome == "duplicate": await report(binding, "hooks-fixture-decisions", "ready")
        with pytest.raises(ValueError):
            await report("wrong" if outcome == "wrong-binding" else binding,
                         "hooks-fixture-decisions", "unknown" if outcome == "unknown" else "ready")
    with pytest.raises(ConfiguredModuleError): adapter.require_complete()


@pytest.mark.asyncio
async def test_source_resolver_uses_prepared_provider_package_for_hook():
    calls = []
    class Resolver:
        async def async_resolve(self, module, source_hint=None):
            calls.append((module, source_hint))
            return SimpleNamespace(resolve=lambda: "exact-selected-package")
    resolver = accounts.AccountResolver(Resolver(), {("hooks-fixture-decisions", SOURCE): "provider-fixture"})
    assert (await resolver.async_resolve("hooks-fixture-decisions", source_hint=SOURCE)).resolve() == "exact-selected-package"
    assert calls == [("provider-fixture", SOURCE)]


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred", [False, True])
async def test_missing_selected_source_never_authorizes_core_entrypoint_fallback(deferred):
    from amplifier_core.module_sources import ModuleNotFoundError as SourceNotFoundError
    def missing():
        raise SourceNotFoundError("synthetic-private-path")
    class Resolver:
        async def async_resolve(self, module, source_hint=None):
            return SimpleNamespace(resolve=missing) if deferred else missing()
    resolver = accounts.AccountResolver(Resolver(), {("hooks-fixture-decisions", SOURCE): "provider-fixture"})
    with pytest.raises(ValueError, match="authorized decision hook source is unavailable"):
        await resolver.async_resolve("hooks-fixture-decisions", source_hint=SOURCE)
    with pytest.raises(ValueError, match="does not match"):
        await resolver.async_resolve("hooks-fixture-decisions", source_hint=SOURCE + "-other")
    with pytest.raises(SourceNotFoundError):
        selected = await resolver.async_resolve("hooks-unrelated", source_hint=SOURCE)
        selected.resolve()


def test_child_composition_keeps_logical_accounts_before_snapshot():
    from amplifier_web.host.children import child_plan
    original = fixture_plan()
    result = child_plan(project(original).plan, {})
    assert [row["instance_id"] for row in result["providers"] if row["module"] == "provider-fixture"] == ["one", "two"]
    assert accounts.ACCOUNTS not in result.get("session", {})
    assert all(accounts.ENVELOPE not in row.get("config", {}) for row in result["hooks"])


def test_child_overlay_cannot_move_inherited_credentials_to_another_source():
    from amplifier_web.host.children import child_plan
    original = fixture_plan()
    with pytest.raises(ValueError, match="inherited account source"):
        child_plan(project(original).plan, {"providers": [{"module": "provider-fixture", "instance_id": "one",
            "source": SOURCE + "-other", "config": {"decisions": {"enabled": True}}}]})


def test_ordinary_mixed_chat_account_keeps_existing_child_source_policy(monkeypatch):
    from amplifier_web.host.children import child_plan
    monkeypatch.setattr(accounts, "catalogs", lambda: {"provider-fixture": {
        "module": "hooks-fixture-decisions", "when": {"chat_enabled": False}}})
    row = account()
    row["config"]["chat_enabled"] = True
    result = child_plan({"providers": [row]}, {"providers": [{"module": "provider-fixture", "instance_id": "one",
        "source": SOURCE + "-other"}]})
    assert result["providers"][0]["source"] == SOURCE + "-other"


def test_child_resume_restores_saved_decisions_and_rebinds_only_current_exact_account():
    saved = credential_bindings(fixture_plan())
    current = fixture_plan()
    current["providers"][1]["config"].update(api_key="rotated-private-key", decisions={"enabled": False})
    current["providers"].append(account("new-parent-account"))
    plan = accounts.restore_child_accounts(copy.deepcopy(current), saved, current)
    rows = [row for row in plan["providers"] if row["module"] == "provider-fixture"]
    assert [row["instance_id"] for row in rows] == ["one", "two"]
    assert rows[0]["config"]["api_key"] == "rotated-private-key"
    assert rows[0]["config"]["decisions"]["enabled"] is True
    current["providers"][1]["source"] += "-changed"
    with pytest.raises(ValueError, match="no longer authorized"):
        accounts.restore_child_accounts(copy.deepcopy(current), saved, current)


@pytest.mark.parametrize("scope", ["self", "named-agent"])
@pytest.mark.parametrize("retained_form", ["logical", "projected"])
def test_retained_child_portable_source_survives_admission_resume_and_projection(
        managed_module_source, tmp_path, scope, retained_form):
    """Use the same guard/composition/restore sequence as Children._execute_admitted."""
    from amplifier_foundation.bundle import BundleModuleResolver
    from amplifier_web.host.children import child_plan

    c = managed_module_source
    legacy = {**account(), "source": str(c.module)}
    retained = credential_bindings({"providers": [legacy]})
    if retained_form == "projected":
        retained = project(retained).plan
    path = tmp_path / "retained-child.json"
    path.write_text(json.dumps(retained))
    retained_bytes = path.read_bytes()
    current = {**account(key="rotated-exact-account-key"), "source": c.portable}
    current["config"]["decisions"]["enabled"] = False
    parent_plan = {"providers": [current]}
    if scope == "named-agent":
        # A selected nested agent's declaration becomes this child's root
        # overlay; the functions do not restore unrelated dormant agents.
        parent_plan["agents"] = {"helper": {"providers": [copy.deepcopy(current)]}}
    parent = project(parent_plan).plan
    overlay = {"providers": [{"module": "provider-fixture", "instance_id": "one",
                              "source": str(c.module)}]}
    original = copy.deepcopy((parent, overlay, retained))
    accounts.check_child_sources(parent, overlay)
    plan = child_plan(parent, overlay)
    current_overlay = parent.get("agents", {}).get("helper", {}) if scope == "named-agent" else {}
    authorized = child_plan(parent, current_overlay)
    before_authorized = copy.deepcopy(authorized)
    restored = accounts.restore_child_accounts(plan, retained, authorized)
    row = restored["providers"][0]
    assert row["source"] == c.portable
    assert row["instance_id"] == "one"
    assert row["config"]["api_key"] == "rotated-exact-account-key"
    assert row["config"]["decisions"] == legacy["config"]["decisions"]
    assert authorized == before_authorized
    assert (parent, overlay, retained) == original
    assert path.read_bytes() == retained_bytes
    # The resumed account must still resolve only its exact prepared source.
    projection = project(restored)
    resolver = accounts.AccountResolver(BundleModuleResolver(
        {"provider-fixture": c.module},
        source_paths={("provider-fixture", c.portable): c.module}),
        projection.aliases)
    assert resolver.resolve("hooks-fixture-decisions", c.portable).resolve() == c.module
    assert accounts.logical_plan(projection.plan)["providers"] == restored["providers"]
    assert ("hooks-fixture-decisions", str(c.module)) not in projection.aliases
    with pytest.raises(ValueError, match="authorized account"):
        resolver.resolve("hooks-fixture-decisions", c.portable.replace(c.commit, "f" * 40))


@pytest.mark.parametrize("change", [
    "revision", "instance", "module", "dirty", "missing-provenance",
    "external-local", "disabled", "duplicate",
])
def test_retained_child_portable_equivalence_cannot_authorize_another_identity(
        managed_module_source, tmp_path, change):
    c = managed_module_source
    retained = credential_bindings({"providers": [{**account(), "source": str(c.module)}]})
    current = {"providers": [{**account(key="current-private-key"), "source": c.portable}]}
    if change == "revision":
        current["providers"][0]["source"] = c.portable.replace(c.commit, "f" * 40)
    elif change == "instance":
        current["providers"][0]["instance_id"] = "other"
    elif change == "module":
        current["providers"][0]["module"] = "provider-other"
    elif change == "dirty":
        c.code.write_text(c.code.read_text().replace("VERSION = 1", "VERSION = 9"))
    elif change == "missing-provenance":
        c.metadata.unlink()
    elif change == "external-local":
        local = tmp_path / "independent-local"
        c.root.rename(local)
        retained["providers"][0]["source"] = str(local / c.module.relative_to(c.root))
    elif change == "disabled":
        current["providers"][0]["enabled"] = False
    else:
        current["providers"].append(copy.deepcopy(current["providers"][0]))
    before = copy.deepcopy((retained, current))
    plan = copy.deepcopy(current)
    with pytest.raises(ValueError, match="no longer authorized"):
        accounts.restore_child_accounts(plan, retained, current)
    assert plan == current
    # Admission protects same-instance inherited credentials. A different
    # instance is a separate declaration, not authority to resume the saved one.
    if change not in {"instance", "disabled", "duplicate"}:
        with pytest.raises(ValueError, match="inherited account source"):
            accounts.check_child_sources(current, retained)
    assert (retained, current) == before


@pytest.mark.parametrize("operation", ["admit", "resume"])
@pytest.mark.parametrize("nested", [False, True])
def test_child_projection_validation_precedes_portable_equivalence(
        managed_module_source, monkeypatch, operation, nested):
    c = managed_module_source
    old = {"providers": [{**account(), "source": str(c.module)}]}
    forged = project(old).plan
    # Even an equivalent portable URI is not permission to fix a mismatched
    # hook/envelope/record projection before its existing validation runs.
    forged["hooks"][0]["source"] = c.portable
    if nested:
        forged = {"providers": [account()], "agents": {"helper": forged}}
    before = copy.deepcopy(forged)
    monkeypatch.setattr("amplifier_web.host.components.portable_module_sources",
                        lambda *a, **kw: pytest.fail("Projection must validate first"))
    with pytest.raises(ValueError, match="logical account/source"):
        if operation == "admit":
            accounts.check_child_sources(old, forged)
        else:
            accounts.restore_child_accounts(copy.deepcopy(old), forged, old)
    assert forged == before


def test_real_core_child_decision_hook_and_resume(tmp_path):
    import os
    import subprocess
    from pathlib import Path
    python = os.environ.get("UNIFIED_RUNTIME_PYTHON")
    if not python:
        pytest.skip("Set UNIFIED_RUNTIME_PYTHON with installed decision hooks for actual-Core child probe")
    result = subprocess.run([python, str(Path(__file__).parent / "fixtures/decision_children_probe.py")],
                            text=True, capture_output=True, timeout=45)
    assert result.returncode == 0, result.stderr + result.stdout
    assert '"child_resume": true' in result.stdout
    assert '"rejected_source_switch": true' in result.stdout


def test_cold_worker_catalog_discovery_does_not_import_provider_packages():
    import os
    import subprocess
    from pathlib import Path
    python = os.environ.get("UNIFIED_RUNTIME_PYTHON")
    if not python:
        pytest.skip("Set UNIFIED_RUNTIME_PYTHON for installed cold-worker catalog discovery")
    root = str(Path(__file__).resolve().parents[1])
    script = """import json,sys
sys.path.insert(0, ROOT)
from amplifier_web.decision_accounts import catalogs
before = {name for name in sys.modules if name.startswith('amplifier_module_provider_')}
assert not before, before
value = catalogs()
assert value.get('provider-jev') == 'hooks-jev-decisions', value
assert value.get('provider-local-decisions') == 'hooks-local-decisions', value
# Azure is independently optional and may have no chat SDK in this thin env.
if 'provider-azure-openai' in value:
    assert value['provider-azure-openai'] == {'module':'hooks-azure-openai-decisions','when':{'chat_enabled':False}}, value
after = {name for name in sys.modules if name.startswith('amplifier_module_provider_')}
assert not after, after
assert catalogs() == value
print(json.dumps({'coldProviderImports': len(after), 'declaredHooks': value}))
""".replace("ROOT", repr(root))
    result = subprocess.run([python, "-I", "-c", script], text=True, capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr + result.stdout
    assert '"coldProviderImports": 0' in result.stdout


def test_catalog_helper_failure_is_cached_without_credentials_or_parent_imports(monkeypatch, real_catalogs):
    import subprocess
    accounts._catalog_snapshot.cache_clear()
    calls = []
    def fail(command, **kwargs):
        calls.append((command, kwargs))
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])
    monkeypatch.setenv("SYNTHETIC_PRIVATE_API_KEY", "must-not-cross")
    monkeypatch.setattr(accounts.subprocess, "run", fail)
    try:
        for _ in range(2):
            with pytest.raises(ValueError) as caught:
                accounts.catalogs()
            assert caught.value.diagnostic_facts['decisionCatalog']['category'] == 'timeout'
        assert len(calls) == 1 and calls[0][0][1] == "-I"
        assert "SYNTHETIC_PRIVATE_API_KEY" not in calls[0][1]["env"]
    finally:
        accounts._catalog_snapshot.cache_clear()


@pytest.mark.parametrize("case,category", [
    ("spawn", "spawn"), ("timeout", "timeout"), ("exit", "nonzero-exit"),
    ("large", "oversized-output"), ("json", "invalid-json"),
    ("unicode", "invalid-json"), ("list", "non-object"),
    ("subprocess", "subprocess-error"),
])
def test_catalog_failure_facts_survive_probe_without_private_output(monkeypatch, real_catalogs, case, category):
    import errno
    import json
    import subprocess
    from amplifier_web import update_diagnostics as diagnostics
    secret = b"/private/provider/token-DO-NOT-RETAIN"
    calls = []
    def run(command, **kwargs):
        calls.append(kwargs)
        assert kwargs["timeout"] == accounts._CATALOG_START_SECONDS == 120 and kwargs["check"] is True
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if case == "spawn":
            raise OSError(errno.EACCES, secret.decode())
        if case == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=secret, stderr=secret)
        if case == "exit":
            raise subprocess.CalledProcessError(37, command, output=secret, stderr=secret)
        if case == "subprocess":
            raise subprocess.SubprocessError(secret.decode())
        output = {"large": secret * 20000, "json": secret,
                  "unicode": b"\xff", "list": b"[]"}[case]
        return subprocess.CompletedProcess(command, 0, stdout=output)
    monkeypatch.setattr(accounts.subprocess, "run", run)
    accounts._catalog_snapshot.cache_clear()
    try:
        for _ in range(2):
            with pytest.raises(ValueError) as caught:
                accounts.catalogs()
            facts = diagnostics.probe_failure(caught.value, "prepare")
            record = diagnostics.probe_record(diagnostics.PROBE_PREFIX + json.dumps(facts))
            assert record["decisionCatalog"]["category"] == category
            assert record["decisionCatalog"]["elapsedMs"] >= 0
            assert "DO-NOT-RETAIN" not in json.dumps(record)
            if case == "exit":
                assert record["decisionCatalog"]["exitCode"] == 37
            if case == "spawn":
                assert record["decisionCatalog"]["osError"] == "EACCES"
            # A caller cannot mutate the cached failure shared by later calls.
            caught.value.diagnostic_facts["decisionCatalog"]["category"] = "changed"
        assert len(calls) == 1
    finally:
        accounts._catalog_snapshot.cache_clear()


def test_catalog_valid_empty_and_copy_semantics(monkeypatch, real_catalogs):
    import subprocess
    for output in (b"{}", b'{"provider-test": {"module": "hooks-test"}}'):
        calls = []
        def run(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stdout=output)
        monkeypatch.setattr(accounts.subprocess, "run", run)
        accounts._catalog_snapshot.cache_clear()
        try:
            value = accounts.catalogs()
            value.clear()
            import json
            assert accounts.catalogs() == json.loads(output)
            assert len(calls) == 1
        finally:
            accounts._catalog_snapshot.cache_clear()


@pytest.mark.parametrize("dont_write_bytecode", [False, True])
def test_real_catalog_provider_import_preserves_parent_bytecode_policy(
        monkeypatch, real_catalogs, tmp_path, dont_write_bytecode):
    """The isolated helper must discover metadata without changing an immutable source."""
    import os
    from pathlib import Path
    import subprocess
    import sys
    import venv

    runtime = tmp_path / "runtime"
    venv.EnvBuilder(with_pip=False).create(runtime)
    python = runtime / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    site = Path(subprocess.check_output(
        [str(python), "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True, timeout=30).strip())
    module_name = "decision_catalog_bytecode_fixture"
    module = site / (module_name + ".py")
    module.write_text(
        "import os, sys\n"
        "def catalog():\n"
        "    assert sys.flags.isolated == 1\n"
        "    assert 'SYNTHETIC_PRIVATE_API_KEY' not in os.environ\n"
        "    assert 'PYTHONPATH' not in os.environ\n"
        "    assert 'PYTHONDONTWRITEBYTECODE' not in os.environ\n"
        "    return {'schema_version': 2, 'validate': lambda value: None,\n"
        "            'provider_module': 'provider-bytecode-fixture',\n"
        "            'backends': [{'decision_only': True}],\n"
        "            'runtime': {'kind': 'hook', 'module': 'hooks-bytecode-fixture'}}\n",
        encoding="utf-8")
    metadata = site / "decision_catalog_bytecode_fixture-1.0.dist-info"
    metadata.mkdir()
    (metadata / "METADATA").write_text(
        "Metadata-Version: 2.1\nName: decision-catalog-bytecode-fixture\nVersion: 1.0\n",
        encoding="utf-8")
    (metadata / "entry_points.txt").write_text(
        f"[amplifier.decision_backends]\nfixture = {module_name}:catalog\n", encoding="utf-8")

    untrusted = tmp_path / "untrusted"
    untrusted.mkdir()
    (untrusted / module.name).write_text("raise AssertionError('untrusted import path')\n", encoding="utf-8")
    monkeypatch.chdir(untrusted)
    monkeypatch.setenv("PYTHONPATH", str(untrusted))
    monkeypatch.setenv("SYNTHETIC_PRIVATE_API_KEY", "must-not-cross")
    # The helper strips this environment setting; its explicit flags must carry
    # the parent policy, including ordinary caching when the parent allows it.
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    assert not list(site.rglob("*.pyc"))
    with monkeypatch.context() as parent:
        parent.setattr(accounts.sys, "executable", str(python))
        parent.setattr(accounts.sys, "dont_write_bytecode", dont_write_bytecode)
        accounts._catalog_snapshot.cache_clear()
        try:
            assert accounts.catalogs() == {"provider-bytecode-fixture": "hooks-bytecode-fixture"}
        finally:
            accounts._catalog_snapshot.cache_clear()
    assert module_name not in sys.modules
    bytecode = list(site.rglob("*.pyc"))
    if dont_write_bytecode:
        assert bytecode == [], "The isolated catalog helper wrote bytecode into its provider source"
    else:
        assert len(bytecode) == 1 and bytecode[0].name.startswith(module_name + ".")


def test_a_first_start_of_the_catalog_helper_as_slow_as_the_slowest_measured_one_gives_the_catalog(
        monkeypatch, real_catalogs):
    """In a new worker environment the first start of the helper compiles the provider packages. Of 85 such
    starts that ``tests/test_windows_chat_setup.py`` measured on a hosted Windows runner, the slowest took
    28.44 s (run 44203691661). A start over the limit fails the start of the conversation.

    The helper here is made up. It answers only a caller that waits at least as long as that start took.
    """
    import subprocess
    slowest, limits = 28.44, []

    def run(command, **kwargs):
        limits.append(kwargs["timeout"])
        if kwargs["timeout"] < slowest:
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, stdout=b'{"provider-test": "hooks-test"}')

    monkeypatch.setattr(accounts.subprocess, "run", run)
    accounts._catalog_snapshot.cache_clear()
    try:
        assert accounts.catalogs() == {"provider-test": "hooks-test"}
        assert limits == [accounts._CATALOG_START_SECONDS]   # one start, with the app's limit
    finally:
        accounts._catalog_snapshot.cache_clear()


def test_a_catalog_helper_that_does_not_end_is_ended_at_the_limit(monkeypatch, real_catalogs, tmp_path):
    """A real helper, started as the app starts it. It connects to this case, sends one byte, and then waits
    until the connection ends. Only that one process has its end of the connection. So the byte shows that
    the helper ran. The end of the connection, which this case does not cause, shows that the process ended.

    The limit is 4 s here. The start must return not before it, and in less than 9 s. So a start with another
    limit (the 10 s of before, or none) fails this case.

    The CI job ``.github/workflows/windows-path-length.yml`` also runs this case on native Windows, with the
    python.exe of an environment that uv made, as a worker environment has it.
    """
    import socket
    import threading
    limit = 4
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(60)
    script = tmp_path / "catalog.py"
    script.write_text("import socket\n"
                      f"link = socket.create_connection(('127.0.0.1', {listener.getsockname()[1]}))\n"
                      "link.sendall(b'r')\n"
                      "link.recv(1)\n", encoding="utf-8")
    monkeypatch.setattr(accounts, "Path", lambda _: SimpleNamespace(with_name=lambda _: script))
    monkeypatch.setattr(accounts, "_CATALOG_START_SECONDS", limit)
    accounts._catalog_snapshot.cache_clear()
    outcome, link = [], None

    def start():
        try:
            outcome.append(accounts.catalogs())
        except ValueError as error:
            outcome.append(error)

    # In a thread, so that a start that does not return fails this case with a message.
    call = threading.Thread(target=start, daemon=True)
    call.start()
    try:
        try:
            link, _ = listener.accept()
        except TimeoutError:
            pytest.fail(f"The helper did not connect to this case in 60 s. The start gave: {outcome}")
        link.settimeout(60)
        assert link.recv(1) == b"r"   # the helper runs
        call.join(90)
        assert not call.is_alive(), "The start of a helper that does not end did not return in 90 s."
        assert len(outcome) == 1 and isinstance(outcome[0], ValueError), outcome
        facts = outcome[0].diagnostic_facts["decisionCatalog"]
        assert facts["category"] == "timeout", facts
        assert limit * 1000 <= facts["elapsedMs"] < 9000, facts
        # The helper process ended: its connection ended, and this case did not end it.
        try:
            ended = link.recv(1) == b""
        except ConnectionError:
            ended = True
        except TimeoutError:
            ended = False
        assert ended, "The helper still had its connection 60 s after the start returned."
    finally:
        # A helper that still runs ends when this case ends the connection. Then the start returns.
        for used in (link, listener):
            if used is not None:
                used.close()
        call.join(60)
        accounts._catalog_snapshot.cache_clear()
        assert not call.is_alive(), "The start still runs 60 s after this case ended the helper's connection."


@pytest.mark.parametrize("value", [
    {"category": []}, {"category": "/secret"}, {"category": "timeout", "elapsedMs": True,
    "stdoutBytes": -1, "exitCode": "/secret", "osError": "/secret", "stderr": "/secret"},
])
def test_untrusted_catalog_probe_record_is_closed(value):
    import json
    from amplifier_web import update_diagnostics as diagnostics
    record = diagnostics.probe_record(diagnostics.PROBE_PREFIX + json.dumps({"ok": False, "decisionCatalog": value}))
    assert record == ({"ok": False, "decisionCatalog": {"category": "timeout"}}
                      if value.get("category") == "timeout" else {"ok": False})


@pytest.mark.skipif(__import__("os").name != "nt", reason="native Windows console observation")
def test_real_catalog_child_does_not_allocate_console(monkeypatch, real_catalogs, tmp_path):
    script = tmp_path / "catalog.py"
    script.write_text("import ctypes as c,json\n"
                      "k=c.WinDLL('kernel32'); k.GetConsoleWindow.restype=c.c_void_p\n"
                      "print(json.dumps({'console': int(k.GetConsoleWindow() or 0)}))\n")
    monkeypatch.setattr(accounts, "Path", lambda _: SimpleNamespace(with_name=lambda _: script))
    accounts._catalog_snapshot.cache_clear()
    try:
        assert accounts.catalogs() == {"console": 0}
    finally:
        accounts._catalog_snapshot.cache_clear()
