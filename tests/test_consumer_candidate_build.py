import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
import tomllib
import os
import subprocess
import sys

import pytest

SPEC = importlib.util.spec_from_file_location('consumer_candidate', Path(__file__).parents[1] / 'scripts/build_consumer_candidate.py')
candidate = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(candidate)


def host_receipt(tmp_path):
    from amplifier_web.app_component_graph import digest, requirements
    graph = [{'name': 'example-host', 'version': '1.0', 'url': 'https://github.com/microsoft/example', 'revision': 'a' * 40}]
    (tmp_path / 'resolution.json').write_text(json.dumps({'ok': True, 'resolved': graph, 'graphSha256': digest(graph)}))
    (tmp_path / 'qualified-overrides.txt').write_text(requirements(graph))
    return graph


def test_host_receipt_does_not_accept_changed_overrides_or_resolution(tmp_path):
    graph = host_receipt(tmp_path)
    assert candidate.qualified_host_inputs(tmp_path) == graph
    (tmp_path / 'qualified-overrides.txt').write_text('example-host>=1\n')
    with pytest.raises(ValueError, match='qualified dependency'):
        candidate.qualified_host_inputs(tmp_path)
    host_receipt(tmp_path)
    report = json.loads((tmp_path / 'resolution.json').read_text())
    report['resolved'][0]['revision'] = 'b' * 40
    (tmp_path / 'resolution.json').write_text(json.dumps(report))
    with pytest.raises(ValueError, match='qualified dependency'):
        candidate.qualified_host_inputs(tmp_path)


def test_collector_preserves_qualified_host_and_pins_worker_only_source(tmp_path):
    graph = host_receipt(tmp_path)
    lock = tmp_path / 'uv.lock'
    lock.write_text('''[[package]]
name = "example-host"
version = "1.0"
source = { git = "https://github.com/microsoft/example?rev=main#''' + 'b' * 40 + '''" }
[[package]]
name = "example-worker"
version = "2.0"
source = { git = "https://github.com/microsoft/worker?rev=main&subdirectory=module#''' + 'c' * 40 + '''" }
''')
    result = candidate.collector_overrides(lock, graph)
    assert 'example@' + 'a' * 40 in result
    assert 'example@' + 'b' * 40 not in result
    assert 'worker@' + 'c' * 40 + '#subdirectory=module' in result


def test_native_candidate_refuses_unfrozen_source_resolution(tmp_path):
    with pytest.raises(ValueError, match='frozen source'):
        candidate.candidate(distributions=tmp_path, host_resolution=tmp_path, source='a' * 40, output=tmp_path / 'new')


def test_collector_uses_canonical_worker_sources_missing_from_host_lock(tmp_path):
    graph = host_receipt(tmp_path)
    wheel = SimpleNamespace(path=tmp_path / 'app.whl')
    value = tomllib.loads(candidate.collector_project(wheel, graph))
    sources = value['tool']['uv']['sources']
    assert sources['amplifier-module-provider-github-copilot']['git'] == 'https://github.com/microsoft/amplifier-module-provider-github-copilot'
    assert sources['example-host']['rev'] == 'a' * 40
    assert 'amplifier-unified @ ' + wheel.path.as_uri() in value['project']['dependencies']


@pytest.mark.parametrize('target,expected', [('darwin-aarch64', 1), ('all', 6), ('unknown-target', 0)])
def test_workflow_selects_only_requested_native_targets(tmp_path, target, expected):
    import yaml
    workflow = yaml.safe_load((Path(__file__).parents[1] / '.github/workflows/consumer-host-candidates.yml').read_text())
    command = workflow['jobs']['select-targets']['steps'][0]['run']
    script = command.split("python3 - <<'PY'\n", 1)[1].rsplit('\nPY', 1)[0]
    output = tmp_path / 'outputs'
    result = subprocess.run([sys.executable, '-c', script], capture_output=True,
                            env=dict(os.environ, SELECTED_TARGET=target, GITHUB_OUTPUT=str(output)))
    if not expected:
        assert result.returncode != 0 and not output.exists()
    else:
        assert result.returncode == 0
        rows = json.loads(output.read_text().split('=', 1)[1])['include']
        assert len(rows) == expected
        assert target == 'all' or rows[0]['target'] == target
