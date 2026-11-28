"""Metadata-only optional feature discovery shared by updates and emergency reset."""
from importlib import metadata
import os

OPTIONAL_EXTRAS={
    'native-desktop': ('amplifier-module-tool-computer-use',),
    'tui': ('amplifier-app-tui',),
    'managed-browser': ('playwright',),
    'decisions-openai': ('amplifier-lib-decisions', 'amplifier-module-provider-openai'),
    'decisions-azure': ('amplifier-lib-decisions', 'amplifier-module-provider-azure-openai'),
    'decisions-jev': ('amplifier-lib-decisions', 'amplifier-module-provider-jev'),
    'decisions-local': ('amplifier-lib-decisions', 'amplifier-module-provider-local-decisions'),
}

def installed_extras(*, path=None):
    """Retain known optional features without loading clients or desktop backends."""
    if path is None and (os.environ.get("AMPLIFIER_CONSUMER_BUNDLE") or os.environ.get("AMPLIFIER_CONSUMER_BUNDLE_SHA256")):
        from .consumer_updates import running_runtime
        runtime = running_runtime()
        if runtime is not None:
            features = runtime.manifest.get('features', [])
            if (not isinstance(features, list) or any(not isinstance(item, str) or item not in OPTIONAL_EXTRAS for item in features)
                    or features != sorted(set(features))):
                raise ValueError('Invalid packaged capability selection')
            return features
    rows = None
    if path is not None:
        rows = {}
        for distribution in metadata.distributions(path=path):
            name = distribution.metadata.get("Name")
            # Emergency repair must tolerate unrelated damaged metadata.
            if isinstance(name, str) and name.strip():
                rows[name.strip().lower().replace("_", "-")] = distribution
    extras=[]
    present={}
    for extra,distributions in sorted(OPTIONAL_EXTRAS.items()):
        for distribution in distributions:
            if distribution not in present:
                try:present[distribution]=metadata.distribution(distribution) if rows is None else rows.get(distribution)
                except metadata.PackageNotFoundError:present[distribution]=None
        if not all(present[name] is not None for name in distributions):continue
        if extra.startswith('decisions-') and not any(
                entry.group == 'amplifier.decision_backends'
                for entry in getattr(present[distributions[-1]], 'entry_points', ())):
            continue
        extras.append(extra)
    return extras

