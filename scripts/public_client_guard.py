"""Standard-library release boundary shared by build scripts (no app import)."""
import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "_review_policy", Path(__file__).resolve().parents[1] / "amplifier_web/review_mode.py")
policy = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(policy)


def source(root, *, static=None, read=None, names=None, validate_assets=True):
    """Check before deriving versions, fetching tags, or changing any output."""
    root = Path(root)
    if read is None:
        read = lambda name: (root / name).read_bytes()
        names = {path.relative_to(root).as_posix() for path in
                 (root / "amplifier_web").rglob("*") if path.is_file()}
        if (root / "components/web-client.source.json").exists():
            names.add("components/web-client.source.json")
    if policy.STAMP in names or any(name.startswith("amplifier_web/review/") for name in names):
        raise ValueError("Unpublished review source cannot enter the public release workflow")
    selection = "components/web-client.source.json"
    if selection not in names:
        return  # Immutable historical source before independent client selection.
    selected = policy.loads(read(selection))
    if (not isinstance(selected, dict) or selected.get("kind") != "amplifier-web-client-source"
            or selected.get("delivery", {}).get("type") not in {"repository", "directory"}):
        raise ValueError("Expected public client source selection")
    if not validate_assets:
        return  # prepare --build must be able to build a newly accepted selection.
    if static is None:
        assets = {name[len(policy.STATIC):]: policy.digest(read(name)) for name in names
                  if name.startswith(policy.STATIC) and not name.endswith("/")
                  and name != policy.STATIC + "client-component.json"}
        component = policy.loads(read(policy.STATIC + "client-component.json"))
        build = policy.loads(read(policy.STATIC + "build.json"))
    else:
        from frontend_build_artifact import regular_tree
        frozen = {name: path.read_bytes() for name, path in regular_tree(static)}
        component = policy.loads(frozen.pop("client-component.json"))
        build = policy.loads(frozen["build.json"])
        assets = {name: policy.digest(data) for name, data in frozen.items()}
    policy.public_assets(selected, component, assets, build)