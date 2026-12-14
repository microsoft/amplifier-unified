"""Worker dependency manifest helpers and legacy runtime path lookup."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
import tomllib
from urllib.parse import urlsplit

_WINDOWS = os.name == 'nt'


def manifest_path():
    return Path(__file__).with_name('runtime_deps') / 'pyproject.toml'


def package_name(value):
    return re.sub(r"[-_.]+", "-", value).lower()


def toml_value(value):
    """Serialize the app-owned generated manifest's basic TOML values."""
    if isinstance(value, dict):
        return '{ ' + ', '.join(json.dumps(key) + ' = ' + toml_value(item) for key, item in value.items()) + ' }'
    if isinstance(value, list):
        return '[' + ', '.join(toml_value(item) for item in value) + ']'
    if isinstance(value, (str, bool, int, float)):
        return json.dumps(value)
    raise ValueError('Unsupported generated runtime manifest value')


def declared_manifest(*, extras=None):
    """Return the app's declared worker dependency manifest bytes."""
    content = manifest_path().read_bytes()
    if extras is None:
        from .app_updates import installed_extras
        extras = installed_extras()
    features = tomllib.loads((Path(__file__).with_name('runtime_deps') / 'features.toml').read_text())['features']
    selected = [requirement for feature in sorted(extras) for requirement in features.get(feature, [])]
    if not selected:
        return content
    from packaging.requirements import Requirement
    value = tomllib.loads(content.decode())
    requirements = value.setdefault('project', {}).setdefault('dependencies', [])
    sources = value.setdefault('tool', {}).setdefault('uv', {}).setdefault('sources', {})
    for requirement in selected:
        parsed = Requirement(requirement)
        name = package_name(parsed.name)
        requirements[:] = [old for old in requirements if package_name(Requirement(old).name) != name]
        source, separator, revision = (parsed.url or '').removeprefix('git+').rpartition('@')
        if not separator or not source.startswith('https://'):
            raise ValueError('Optional worker support requires a declared Git source.')
        sources.setdefault(name, {'git': source, 'rev': revision})
        requirements.append(parsed.name + ('[' + ','.join(sorted(parsed.extras)) + ']' if parsed.extras else ''))
    return ('\n'.join(json.dumps(key) + ' = ' + toml_value(row) for key, row in value.items()) + '\n').encode()


def receipt_directory(home, generation=None):
    root = Path(home) / 'updates'
    return root / 'releases' / generation if generation else root / 'baseline-runtime'


def manifest_content(home, generation=None):
    recorded = receipt_directory(home, generation) / 'runtime.toml'
    if recorded.exists():
        return recorded.read_bytes()
    return declared_manifest()


def project_path(home, generation=None, *, content=None):
    alias = receipt_directory(home, generation) / 'runtime-project.json'
    if alias.exists():
        if content is not None and content != manifest_content(home, generation):
            raise ValueError('Qualified project manifest changed')
        value = json.loads(alias.read_text())
        name = value.get('project', '')
        if not isinstance(name, str) or not re.fullmatch(r'q-[a-f0-9]{32}(?:-[a-f0-9]{8})?', name):
            raise ValueError('Invalid qualified worker project identity')
        target = Path(home) / 'runtime' / name
        if target.is_symlink() or not target.resolve().is_relative_to((Path(home) / 'runtime').resolve()):
            raise ValueError('Qualified worker project is outside its owner')
        return target
    digest = hashlib.sha256(manifest_content(home, generation) if content is None else content)
    if generation:
        digest.update(generation.encode())
    return Path(home) / 'runtime' / digest.hexdigest()[:16]


def prepare_project(home, generation=None, *, content=None):
    content = manifest_content(home, generation) if content is None else content
    project = project_path(home, generation, content=content)
    if _WINDOWS:
        from .windows_files import directory
        with directory(project, owned_root=home, create=True) as pinned:
            try:
                existing = pinned.read_private('pyproject.toml', limit=1024 * 1024)
            except FileNotFoundError:
                existing = None
            if existing != content:
                pinned.publish_private('pyproject.toml', content, replace=True)
            receipt = receipt_directory(home, generation) / 'runtime.lock'
            if receipt.exists():
                with directory(receipt.parent, owned_root=home) as recorded:
                    lock_bytes = recorded.read_private(receipt.name, limit=1024 * 1024)
                try:
                    existing_lock = pinned.read_private('uv.lock', limit=1024 * 1024)
                except FileNotFoundError:
                    pinned.publish_private('uv.lock', lock_bytes)
                else:
                    if existing_lock != lock_bytes:
                        raise ValueError('The recorded worker lock changed; its update receipt was preserved.')
        return project
    project.mkdir(parents=True, exist_ok=True)
    target = project / 'pyproject.toml'
    if not target.exists() or target.read_bytes() != content:
        from .deployment import write_private
        write_private(target, content.decode(), owned_root=home)
    receipt = receipt_directory(home, generation) / 'runtime.lock'
    if receipt.exists():
        lock = project / 'uv.lock'
        if lock.exists() and lock.read_bytes() != receipt.read_bytes():
            raise ValueError('The recorded worker lock changed; its update receipt was preserved.')
        if not lock.exists():
            shutil.copy2(receipt, lock)
    return project


def locked_sources(project):
    project = Path(project)
    path = project if project.is_file() else project / 'uv.lock'
    if not path.exists():
        return {}
    data = tomllib.loads(path.read_text())
    return {row['name']: urlsplit(row['source']['git']) for row in data.get('package', [])
            if row.get('source', {}).get('git')}


class ProtectedRuntimeSource(ValueError):
    def __init__(self, package, reason='runtime-override-protected'):
        self.diagnostic_facts = {'reason': reason, **({'package': package} if package else {})}
        super().__init__('An explicit runtime source override was preserved; resolve it before updating.')
