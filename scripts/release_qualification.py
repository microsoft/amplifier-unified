"""Bind release checks to one candidate and cache only resolved builds.

This file is copied from the workflow checkout before selecting a historical
application revision. All application paths are relative to the working tree.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import sysconfig
import tomllib


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def files(folder, names):
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in names}


def write(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2) + '\n')


def identity(root):
    return {'revision': run('git', '-C', str(root), 'rev-parse', 'HEAD'),
            'version': tomllib.loads((root / 'pyproject.toml').read_text())['project']['version']}


HOST_FILES = ('resolution.json', 'qualified-overrides.txt', 'development.lock')
LANES = ('package', 'frontend', 'runtime')


def candidate(root, evidence):
    report = json.loads((evidence / 'resolution.json').read_text())
    if report.get('ok') is not True:
        raise ValueError('Host dependency resolution did not succeed')
    value = {'schema': 1, **identity(root), 'hostEvidence': files(evidence, HOST_FILES)}
    write(evidence / 'candidate.json', value)
    return digest(value)


def verify_candidate(root, evidence, expected):
    value = json.loads((evidence / 'candidate.json').read_text())
    if digest(value) != expected or any(value.get(k) != v for k, v in identity(root).items()):
        raise ValueError('Qualification does not match the selected application candidate')
    if value.get('hostEvidence') != files(evidence, HOST_FILES):
        raise ValueError('Candidate host dependency evidence changed')
    return value


def checkout_identity(path):
    run('git', '-C', str(path), 'diff', '--exit-code', 'HEAD')
    return run('git', '-C', str(path), 'rev-parse', 'HEAD')


def build_identity(root, runtime):
    """uv has already refreshed/locked all moving refs before this cache key."""
    flags = ('RUSTFLAGS', 'CARGO_ENCODED_RUSTFLAGS', 'CARGO_BUILD_TARGET',
             'CC', 'CFLAGS', 'CPPFLAGS', 'LDFLAGS', 'MACOSX_DEPLOYMENT_TARGET',
             'MATURIN_PEP517_ARGS', 'CARGO_PROFILE_RELEASE_LTO', 'CARGO_PROFILE_RELEASE_CODEGEN_UNITS')
    return {
        'schema': 1,
        'resolvedInputs': files(runtime, ('uv.lock', 'pyproject.toml', 'build-constraints.txt')),
        'loopLive': checkout_identity(root / '.ci/loop-live'),
        'recipes': checkout_identity(root / '.ci/recipes'),
        'platform': {'system': sys.platform, 'machine': platform.machine(),
                     'osRelease': Path('/etc/os-release').read_text() if Path('/etc/os-release').exists() else platform.platform(),
                     'image': os.environ.get('ImageOS'), 'imageVersion': os.environ.get('ImageVersion')},
        'python': {'version': sys.version, 'abi': sysconfig.get_config_var('SOABI'),
                   'implementation': sys.implementation.name},
        'tools': {'uv': run('uv', '--version'), 'rustc': run('rustc', '--version', '--verbose'),
                  'cargo': run('cargo', '--version'), 'cc': run('cc', '--version'),
                  'maturin': importlib.metadata.version('maturin')},
        # Bind relevant flags without copying arbitrary environment contents into
        # evidence. Compiler flags can themselves contain private definitions.
        'buildEnvironment': {name: digest(os.environ.get(name, '')) for name in flags},
    }


def build_cache_keys(build):
    # uv validates individual package sources against the freshly resolved lock.
    # A partial restore is build material, never a qualification receipt.
    family = {name: build[name] for name in
              ('schema', 'platform', 'python', 'tools', 'buildEnvironment')}
    prefix = 'release-runtime-v2-' + digest(family) + '-'
    return prefix + digest(build), prefix


def runtime_project(root, runtime, evidence=None):
    runtime.mkdir(parents=True)
    source = (root / 'amplifier_web/runtime_deps/pyproject.toml').read_text()
    constraint = 'maturin==' + importlib.metadata.version('maturin')
    if '[tool.uv]\n' not in source or 'build-constraint-dependencies' in source:
        raise ValueError('Review the runtime build configuration before qualification')
    source = source.replace('[tool.uv]\n', '[tool.uv]\nbuild-constraint-dependencies = [' + json.dumps(constraint) + ']\n', 1)
    if evidence is not None:
        # Overrides constrain dependencies only when selected; they never add
        # platform-only packages from the original Linux host to this runtime.
        sys.path.insert(0, str(root))
        from amplifier_web.app_component_graph import digest as graph_digest, requirements, validate_graph
        from amplifier_web.runtime_environment import toml_value
        report = json.loads((evidence / 'resolution.json').read_text())
        graph = report.get('resolved')
        if (report.get('ok') is not True or validate_graph(graph) != graph
                or report.get('graphSha256') != graph_digest(graph)
                or (evidence / 'qualified-overrides.txt').read_text() != requirements(graph)):
            raise ValueError('Original host dependency evidence changed')
        config = tomllib.loads(source)
        uv = config['tool']['uv']
        def name(raw):
            return re.sub(r'[-_.]+', '-', re.match(r'[A-Za-z0-9_.-]+', raw).group().lower())
        overrides = {name(raw): raw for raw in uv.get('override-dependencies', [])}
        for item in graph:
            if item['name'] == APP:
                continue
            overrides[item['name']] = requirements([item]).strip()
            origins = uv.setdefault('sources', {})
            origins.pop(item['name'], None)
            if item.get('url'):
                origins[item['name']] = {'git': item['url'], 'rev': item['revision']}
                if item.get('subdirectory'):
                    origins[item['name']]['subdirectory'] = item['subdirectory']
        uv['override-dependencies'] = [overrides[key] for key in sorted(overrides)]
        # uv add edits these tables before resolution. A root inline table is
        # valid TOML, but uv cannot add dependencies or sources to that shape.
        def table(value, path=()):
            lines = ['[' + '.'.join(json.dumps(key) for key in path) + ']'] if path else []
            lines.extend(json.dumps(key) + ' = ' + toml_value(item)
                         for key, item in value.items() if not isinstance(item, dict))
            for key, item in value.items():
                if isinstance(item, dict):
                    lines.extend(['', table(item, (*path, key))])
            return '\n'.join(lines)
        source = table(config).lstrip('\n') + '\n'
    (runtime / 'pyproject.toml').write_text(source)
    (runtime / 'build-constraints.txt').write_text(constraint + '\n')


def graph(python):
    probe = '''import importlib.metadata as m,json
rows=[{'name':d.metadata['Name'],'version':d.version,
       'direct':json.loads(d.read_text('direct_url.json') or 'null')} for d in m.distributions()]
print(json.dumps(sorted(rows,key=lambda row:row['name'])))'''
    return json.loads(run(str(python), '-I', '-c', probe))


def core_wheel(python):
    """Record the installed native binary without importing any CLI or app."""
    probe = '''import hashlib,importlib.metadata as m,importlib.machinery as machinery,json,platform,sys
d=m.distribution('amplifier-core')
native=[p for p in d.files or [] if str(p).startswith('amplifier_core/_engine.') and any(str(p).endswith(s) for s in machinery.EXTENSION_SUFFIXES)]
print(json.dumps({'version':d.version,'direct':json.loads(d.read_text('direct_url.json') or 'null'),
 'wheel':d.read_text('WHEEL'),'native':[{'name':str(p),'sha256':hashlib.sha256(d.locate_file(p).read_bytes()).hexdigest()} for p in native],
 'python':sys.version,'machine':platform.machine(),
 'cliInstalled':any(x.metadata['Name'].lower().replace('_','-')=='amplifier-app-cli' for x in m.distributions())}))'''
    value = json.loads(run(str(python), '-I', '-c', probe))
    if (value['direct'] is not None or not value['wheel'] or 'Root-Is-Purelib: false' not in value['wheel']
            or len(value['native']) != 1 or value['cliInstalled']):
        raise ValueError('Core must be a registry native wheel without amplifier-app-cli')
    return value


def runtime_snapshot(root, runtime):
    build = json.loads((runtime / 'build-identity.json').read_text())
    if build != build_identity(root, runtime):
        raise ValueError('Runtime source or toolchain changed after cache selection')
    value = {'build': digest(build), 'recipes': checkout_identity(root / '.ci/recipes'),
             'graph': graph(runtime / '.venv/bin/python')}
    policy = tomllib.loads((runtime / 'pyproject.toml').read_text()).get('tool', {}).get('uv', {})
    if 'amplifier-core' in policy.get('no-build-package', []):
        value['coreWheel'] = core_wheel(runtime / '.venv/bin/python')
    return value


def receipt(root, evidence, expected, lane, destination, runtime=None, dist=None):
    selected = verify_candidate(root, evidence, expected)
    value = {'schema': 1, 'candidate': expected, 'revision': selected['revision'], 'lane': lane}
    if lane == 'runtime':
        qualified = json.loads((runtime / 'qualified-runtime.json').read_text())
        if runtime_snapshot(root, runtime) != qualified:
            raise ValueError('Runtime graph changed during qualification')
        value['runtime'] = digest(qualified)
    if lane == 'package':
        names = sorted(p.name for p in dist.iterdir() if p.suffix == '.whl' or p.name.endswith('.tar.gz') or p.name == 'SHA256SUMS')
        if len(names) != 3:
            raise ValueError('Expected the verified wheel, source archive and checksums')
        if (root / 'amplifier_web/consumer_composition.py').is_file():
            # The original package job creates the common archive exactly once.
            # Qualification binds it alongside the wheel, never reconstructing it.
            sys.path.insert(0, str(root))
            from amplifier_web.consumer_composition import verify_application
            common = dist / f"amplifier-application-{selected['version']}.zip"
            verify_application(dist / f"amplifier_unified-{selected['version']}-py3-none-any.whl",
                               common, version=selected['version'], revision=selected['revision'])
            names.append(common.name)
        value['distributions'] = files(dist, names)
    write(destination, value)


def verify_receipts(root, evidence, expected, receipts, dist):
    selected = verify_candidate(root, evidence, expected)
    for lane in LANES:
        value = json.loads((receipts / (lane + '.json')).read_text())
        if (value.get('lane') != lane or value.get('candidate') != expected
                or value.get('revision') != selected['revision']):
            raise ValueError('Qualification receipt belongs to a different candidate or lane')
        if lane == 'package':
            recorded = value.get('distributions', {})
            if not recorded or any(Path(name).name != name for name in recorded):
                raise ValueError('Malformed distribution receipt')
            actual = sorted(p.name for p in dist.iterdir() if p.is_file())
            if actual != sorted(recorded) or files(dist, actual) != recorded:
                raise ValueError('Distributions changed after Python qualification')
        if lane == 'runtime' and value.get('runtime') != digest(json.loads((receipts / 'qualified-runtime.json').read_text())):
            raise ValueError('Runtime qualification evidence changed')


APP = 'amplifier-unified'
# Each text says what one recorded graph has. A graph is not the whole run.
HOST = ("This run's host resolution has it", "This run's host resolution does not have")
TESTS = ("The environment of this run's runtime tests has it", "The environment of this run's runtime tests does not have")


def source(row):
    """The Git origin of one package row, or None when the row is not from Git.

    A row has one of two forms: an install record as uv wrote it ('direct'), or
    a row of the host resolution or of the Windows plan ('url', 'revision').
    """
    if 'direct' in row:
        direct = row['direct'] or {}
        vcs = direct.get('vcs_info') or {}
        if vcs.get('vcs') != 'git':
            return None
        if not direct.get('url'):
            raise ValueError(f"{row['name']} has a Git install record without a repository URL")
        return {'url': direct['url'], 'revision': vcs.get('commit_id'),
                'subdirectory': direct.get('subdirectory') or ''}
    if not row.get('url'):
        return None
    return {'url': row['url'], 'revision': row.get('revision'), 'subdirectory': row.get('subdirectory') or ''}


def sources(rows):
    """The origin of every row by its normalized package name."""
    result = {}
    for row in rows:
        name = re.sub(r'[-_.]+', '-', row['name'].lower())
        if name in result:
            raise ValueError(f'{name} is recorded twice')
        result[name] = source(row)
    return result


def place(origin):
    """Repository and subdirectory. An ending '.git' or '/' does not count."""
    url = origin['url'].rstrip('/')
    return url[:-4] if url.endswith('.git') else url, origin['subdirectory']


def address(origin):
    return origin['url'] + ('#subdirectory=' + origin['subdirectory'] if origin['subdirectory'] else '')


def at(origin):
    return f"at {origin['revision']}" if origin['revision'] else 'with no recorded commit'


def difference(name, shipped, other, known, words):
    """None when both are the same Git commit of the same place.

    Else what is known, and whether both are known commits of the same place.
    A Git origin without a recorded commit is never equal to another one.
    Two sources that are not Git have no commit to compare. A graph that
    does not have the component is a difference.
    """
    if not shipped and other is None and known:
        return None
    same_place = bool(shipped and other and place(shipped) == place(other))
    if same_place and shipped['revision'] and shipped['revision'] == other['revision']:
        return None
    if not shipped:
        first = 'from a source that is not Git'
    elif same_place:
        first = at(shipped)
    else:
        first = f'{at(shipped)} from {address(shipped)}'
    if same_place:
        second = f'{words[0]} {at(other)}.'
    elif not known:
        second = f'{words[1]} {name}.'
    elif other:
        second = f'{words[0]} {at(other)} from {address(other)}.'
    else:
        second = f'{words[0]} from a source that is not Git.'
    return (f'The Windows setup file has {name} {first}. {second}',
            bool(same_place and shipped['revision'] and other['revision']))


def qualified_sources(evidence):
    """The host graph that this run resolved once and bound into the candidate."""
    return sources(json.loads((evidence / 'resolution.json').read_text())['resolved'])


def verify_consumer(root, evidence, expected, plan, receipts):
    """Before publication, require this run's commits in the Windows plan.

    Ordinary Windows installs resolve the current channel; a selected native
    handoff constrains shared dependencies to its original host graph. For each row of the plan except the app:
    when the plan or the host resolution has it from Git, it must be the same
    Git commit of the same repository and subdirectory in the plan, in the host
    resolution and in the graph of the runtime tests. A row that only the host
    resolution has is not looked at; that is the development environment.
    Registry versions are not compared.
    """
    verify_candidate(root, evidence, expected)
    qualified = qualified_sources(evidence)
    runtime = json.loads((receipts / 'qualified-runtime.json').read_text())
    receipt = json.loads((receipts / 'runtime.json').read_text())
    if receipt.get('candidate') != expected or receipt.get('runtime') != digest(runtime):
        raise ValueError('The runtime graph is not the one that this candidate was tested with')
    tested = sources(runtime['graph'])
    checked, problems = [], []
    for name, shipped in sources(json.loads(plan.read_text())['graph']).items():
        if name == APP or (shipped is None and qualified.get(name) is None):
            continue
        found = [problem for problem in (
            difference(name, shipped, qualified.get(name), name in qualified, HOST),
            difference(name, shipped, tested.get(name), name in tested, TESTS)) if problem]
        if found:
            problems += found
            continue
        print(f"{name} {shipped['revision']}: the same commit in this run's host resolution "
              "and in the environment of its runtime tests.")
        checked.append(name)
    # Every difference in one error, one line each: a new run does not repair
    # some of them, so the person must see all of them at once.
    if problems:
        # Two commits of one place: a branch can have moved between two resolutions
        # of this run. The tool does not know the cause, so the remedy has its condition.
        again = (' If a branch moved during this run, run all jobs again.'
                 if any(moved for line, moved in problems) else '')
        raise ValueError('\n'.join([*(line for line, moved in problems),
                                    'This run stops before it publishes.' + again]))
    print(f"{len(checked)} Git components of the Windows setup file were compared. None differs.")
    return checked


def verify_native_consumer(root, evidence, expected, native_graph, receipts):
    """Constrain a separately verified complete native graph to shared inputs.

    Callers first verify every native row against its materialized lock/wheels
    and actual installed probe. Ordinary host/runtime suites are narrower:
    compare their shared Git identities, and retain which native components
    they never recorded. An editable runtime row has no qualified Git identity;
    it is reported as such, never converted into a matching Git test result.
    """
    from amplifier_web.app_component_graph import validate_graph
    verify_candidate(root, evidence, expected)
    native_graph = validate_graph(native_graph)
    qualified = qualified_sources(evidence)
    runtime = json.loads((receipts / 'qualified-runtime.json').read_text())
    receipt = json.loads((receipts / 'runtime.json').read_text())
    if receipt.get('candidate') != expected or receipt.get('runtime') != digest(runtime):
        raise ValueError('The runtime graph is not the one that this candidate was tested with')
    tested = sources(runtime['graph'])
    editable = {re.sub(r'[-_.]+', '-', row['name'].lower()) for row in runtime['graph']
                if (row.get('direct') or {}).get('dir_info', {}).get('editable') is True}
    scope = {'hostCompared': [], 'runtimeCompared': [], 'hostAbsent': [],
             'runtimeAbsent': [], 'runtimeEditable': []}
    conflicts = []
    for name, shipped in sources(native_graph).items():
        if name == APP or shipped is None and qualified.get(name) is None and tested.get(name) is None:
            continue
        for rows, words, prefix in ((qualified, HOST, 'host'), (tested, TESTS, 'runtime')):
            if name not in rows:
                scope[prefix + 'Absent'].append(name)
            elif prefix == 'runtime' and name in editable and rows[name] is None:
                scope['runtimeEditable'].append(name)
            else:
                problem = difference(name, shipped, rows[name], True, words)
                if problem:
                    conflicts.append(problem[0])
                else:
                    scope[prefix + 'Compared'].append(name)
    if conflicts:
        raise ValueError('\n'.join([*conflicts, 'This run stops before it publishes.']))
    return scope


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('candidate', 'verify-candidate', 'runtime-project', 'cache-key', 'runtime-snapshot', 'core-wheel', 'receipt', 'verify-receipts',
                                            'verify-consumer'))
    parser.add_argument('--evidence', type=Path)
    parser.add_argument('--candidate')
    parser.add_argument('--runtime', type=Path)
    parser.add_argument('--lane', choices=LANES)
    parser.add_argument('--destination', type=Path)
    parser.add_argument('--receipts', type=Path)
    parser.add_argument('--dist', type=Path, default=Path('dist'))
    parser.add_argument('--output', type=Path)
    parser.add_argument('--python', type=Path, default=Path(sys.executable))
    parser.add_argument('--plan', type=Path)
    args = parser.parse_args()
    root = Path.cwd()
    output = None
    if args.command == 'candidate':
        output = ('candidate', candidate(root, args.evidence))
    elif args.command == 'verify-candidate':
        verify_candidate(root, args.evidence, args.candidate)
    elif args.command == 'runtime-project':
        runtime_project(root, args.runtime, args.evidence)
    elif args.command == 'cache-key':
        value = build_identity(root, args.runtime)
        write(args.runtime / 'build-identity.json', value)
        key, restore_key = build_cache_keys(value)
        output = ('key', key)
        if args.output:
            with args.output.open('a') as stream:
                stream.write(f'restore-key={restore_key}\n')
    elif args.command == 'runtime-snapshot':
        write(args.runtime / 'qualified-runtime.json', runtime_snapshot(root, args.runtime))
    elif args.command == 'core-wheel':
        write(args.destination, core_wheel(args.python))
    elif args.command == 'receipt':
        receipt(root, args.evidence, args.candidate, args.lane, args.destination, args.runtime, args.dist)
    elif args.command == 'verify-consumer':
        verify_consumer(root, args.evidence, args.candidate, args.plan, args.receipts)
    else:
        verify_receipts(root, args.evidence, args.candidate, args.receipts, args.dist)
    if output:
        if args.output:
            with args.output.open('a') as stream:
                stream.write(f'{output[0]}={output[1]}\n')
        print(output[1])


if __name__ == '__main__':
    main()
