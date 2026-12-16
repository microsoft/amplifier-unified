"""Repository-owned behavior defaults and version-matched installed resources."""
from pathlib import Path
from urllib.parse import urlsplit

SHELL_BEHAVIOR_URI = "git+https://github.com/microsoft/amplifier-unified@main#subdirectory=behaviors/unified-shell.yaml"
DESKTOP_COPILOT_BEHAVIOR_URI = "git+https://github.com/microsoft/amplifier-unified@main#subdirectory=behaviors/desktop-copilot.yaml"
IMAGEGEN_BEHAVIOR_URI = "git+https://github.com/microsoft/amplifier-bundle-imagegen@main#subdirectory=behaviors/imagegen.yaml"
COMPUTER_USE_BEHAVIOR_URI = "git+https://github.com/microsoft/amplifier-bundle-computer-use@main#subdirectory=behaviors/computer-use.yaml"
CONTEXT_INTELLIGENCE_BEHAVIOR_URI = "git+https://github.com/microsoft/amplifier-bundle-context-intelligence@main#subdirectory=behaviors/context-intelligence.yaml"
ROUTING_BEHAVIOR_URI = "git+https://github.com/microsoft/amplifier-bundle-routing-matrix@main#subdirectory=behaviors/routing.yaml"
DEFAULT_BEHAVIORS = {
    SHELL_BEHAVIOR_URI: "Amplifier shell",
    IMAGEGEN_BEHAVIOR_URI: "Image generation",
    CONTEXT_INTELLIGENCE_BEHAVIOR_URI: "Context intelligence",
    ROUTING_BEHAVIOR_URI: "Model routing",
}
APPENDED_DEFAULTS = tuple(uri for uri in DEFAULT_BEHAVIORS if uri != SHELL_BEHAVIOR_URI)


def default_behavior_uri(uri):
    """Recognize a default without replacing an explicitly pinned source."""
    if not isinstance(uri, str) or not uri.startswith("git+https://github.com/"):
        return None
    def identity(value):
        parsed = urlsplit(value.removeprefix("git+"))
        path = parsed.path.rsplit("@", 1)[0].removesuffix(".git")
        return path, parsed.fragment
    return next((default for default in DEFAULT_BEHAVIORS
                 if identity(default) == identity(uri)), None)


def resource_root():
    packaged = Path(__file__).parent / "bundle_data"
    if packaged.is_dir():
        return packaged
    return Path(__file__).resolve().parent.parent


def app_behaviors(settings):
    bundle = settings.get("bundle") if isinstance(settings.get("bundle"), dict) else {}
    metadata = settings.get("web_bundles") if isinstance(settings.get("web_bundles"), dict) else {}
    excluded = metadata.get("excluded")
    entries = metadata.get("entries")
    disabled = set(excluded) if isinstance(excluded, list) else set()
    disabled.update(row.get("uri") for row in (entries if isinstance(entries, list) else ())
                    if isinstance(row, dict) and row.get("enabled") is False)
    disabled = {default_behavior_uri(uri) or uri for uri in disabled}
    if "app" in bundle and isinstance(bundle["app"], list):
        behaviors, seen = [], set()
        for uri in bundle["app"]:
            if (isinstance(uri, str) and uri.startswith("git+https://github.com/microsoft/amplifier-bundle-computer-use")
                    and urlsplit(uri.removeprefix("git+")).path.rsplit("@", 1)[0].removesuffix(".git") == "/microsoft/amplifier-bundle-computer-use"):
                continue  # Retired built-in controller; historical settings remain inspectable.
            canonical = default_behavior_uri(uri)
            if canonical is None or canonical not in seen:
                behaviors.append(uri)
            if canonical:
                seen.add(canonical)
        # Upgrade existing lists without writing settings, changing order/pins,
        # or restoring an opted-out capability. Explicit re-adds still win.
        for uri in APPENDED_DEFAULTS:
            if uri not in seen and uri not in disabled:
                behaviors.append(uri)
        return behaviors
    return [uri for uri in DEFAULT_BEHAVIORS if uri not in disabled]


def resolve_builtin_behavior(uri):
    if uri == SHELL_BEHAVIOR_URI:
        # Keep the repository boundary explicit for Foundation namespace lookup.
        return resource_root().as_uri() + "#subdirectory=behaviors/unified-shell.yaml"
    if uri == DESKTOP_COPILOT_BEHAVIOR_URI:
        return resource_root().as_uri() + "#subdirectory=behaviors/desktop-copilot.yaml"
    return uri


RETIRED_CONTROL_MODULES = frozenset({'tool-ui-use', 'tool-computer-use', 'hook-computer-use'})
RETIRED_CONTROL_CONTEXT = frozenset({
    'ui-use-behavior:../context/ui-use.md',
    'computer-use:context/computer-use-awareness.md',
})


def retire_control_context(context):
    """Remove known controller-owned includes, never search or rewrite user prose."""
    if not isinstance(context, dict):
        return context
    result = {key: value for key, value in context.items() if key not in RETIRED_CONTROL_CONTEXT}
    if isinstance(result.get('include'), list):
        result['include'] = [value for value in result['include']
                             if not isinstance(value, str) or value not in RETIRED_CONTROL_CONTEXT]
    return result


def retire_control_modules(node):
    """Trim unsupported built-ins from a composed plan; source documents stay intact."""
    for kind in ('tools', 'hooks'):
        if kind in node:
            node[kind] = [row for row in node[kind] if row.get('module') not in RETIRED_CONTROL_MODULES]
    if 'context' in node:
        node['context'] = retire_control_context(node['context'])
    # In an agent definition `agents` can be a selector that limits its
    # sub-agents ("none", "all" or a list of names). Only a roster declares modules.
    agents = node.get('agents')
    if isinstance(agents, dict):
        for name in list(agents):
            if name == 'computer-use:computer-operator':
                del agents[name]
            elif isinstance(agents[name], dict):
                retire_control_modules(agents[name])
    return node
