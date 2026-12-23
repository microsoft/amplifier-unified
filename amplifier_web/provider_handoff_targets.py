"""Target seams and static-key eligibility for consent-scoped provider handoff (U-5).

Implements LH5/LH6 (contracts/local-app-setup-handoff.v1.md):
- Registered targets only: Vigil (`vigil:<slug>`) and Agent Instance (`agent-instance:<slug>`).
- Zero arbitrary agent-supplied filesystem paths; zero runtime coupling to Amplifier.
- POSIX-first (`0700` dir / `0600` file, symlink/ancestor checks, `dir_fd` + `O_NOFOLLOW` atomic write,
  or target-owned `vigil secret` stdin command with zero secret bytes in argv).
- Truthful `unavailable` on Windows until Windows ACL verification is implemented.
- Eligible credentials in v1: enabled, exportable static API keys from `keys.env` or explicit
  configuration (ambient service environment excluded by default unless explicitly opted in;
  ChatGPT OAuth and GitHub Copilot are always ineligible).
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess

from .errors import AppError
from .host.config import (
    _read_keys,
    credential_environment_source,
    declared_shared_home,
    expand_environment,
    load_config,
)
from .setup import PROVIDER_ENV, _SERVICE_NAMES, credential_field, key_preview

TARGET_RE = re.compile(r'^(vigil|agent-instance):([a-z0-9][a-z0-9_-]{0,63})$')
SECRET_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')
INELIGIBLE_MODULES = frozenset({'provider-openai-chatgpt', 'provider-github-copilot'})
DEFAULT_SECRET_NAME = 'model-key'


class HandoffUncertainError(AppError):
    """Raised when target delivery outcome cannot be confirmed (e.g. subprocess timeout)."""


@dataclass(frozen=True)
class TargetSpec:
    target_id: str
    kind: str
    slug: str
    secret_name: str
    label: str
    home: Path
    secrets_dir: Path
    delivery_mode: str
    cli_path: Path | None
    replaces_existing: bool


def parse_target_id(target: str, secret_name: str | None = None) -> tuple[str, str, str]:
    """Validate registered target ID and secret name; reject paths and traversal."""
    if not isinstance(target, str):
        raise AppError('Choose a registered target ID such as vigil:<name> or agent-instance:<name>.', 400)
    match = TARGET_RE.fullmatch(target.strip())
    if not match:
        raise AppError(
            'Target must be a registered Vigil or Agent Instance ID (vigil:<slug> or agent-instance:<slug>); '
            'filesystem paths are not accepted.',
            400,
            code='invalid_handoff_target',
        )
    sec = DEFAULT_SECRET_NAME if secret_name is None else secret_name
    if not isinstance(sec, str) or not SECRET_NAME_RE.fullmatch(sec):
        raise AppError(
            'Secret name must contain only lowercase letters, digits, underscores, or hyphens.',
            400,
            code='invalid_handoff_target',
        )
    return match.group(1), match.group(2), sec


def _data_home(override_root: Path | None = None) -> Path:
    if override_root is not None:
        return Path(override_root)
    xdg = os.environ.get('XDG_DATA_HOME', '').strip()
    if xdg:
        return Path(xdg).expanduser()
    return Path.home() / '.local' / 'share'


def _require_safe_dir(path: Path, *, owner_only: bool, allow_root: bool = False) -> os.stat_result:
    if path.is_symlink():
        raise AppError('Refused: target directory path contains a symbolic link.', 409, code='unsafe_target_path')
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise AppError('Registered target directory was not found on this host.', 404, code='target_not_found') from exc
    if not stat.S_ISDIR(st.st_mode):
        raise AppError('Registered target path is not a directory.', 409, code='unsafe_target_path')
    uid = os.geteuid()
    allowed_uids = {uid, 0} if allow_root else {uid}
    if st.st_uid not in allowed_uids:
        raise AppError('Refused: target directory is not owned by the current user.', 409, code='unsafe_target_path')
    if allow_root and st.st_uid == 0 and (st.st_mode & stat.S_ISVTX):
        return st  # Sticky root-owned tmp directories (e.g. /tmp) are safe ancestors.
    forbidden = 0o077 if owner_only else 0o022
    if st.st_mode & forbidden:
        raise AppError(
            'Refused: target directory permissions are too broad (must be owner-only).',
            409,
            code='unsafe_target_path',
        )
    return st


def _verify_ancestors(base: Path, kind_dir: Path, home: Path, secrets_dir: Path) -> None:
    """Verify ancestors against symlinks and group/world-writable permissions."""
    # Check user-controlled ancestors above base (stop at sticky root tmp or filesystem root).
    resolved_base = base.resolve() if base.exists() and not base.is_symlink() else base
    if base.is_symlink():
        raise AppError('Refused: target data root is a symbolic link.', 409, code='unsafe_target_path')
    for ancestor in reversed(resolved_base.parents):
        if ancestor == ancestor.parent:
            continue
        st = os.lstat(ancestor)
        if st.st_uid == os.geteuid() and (st.st_mode & 0o022):
            raise AppError(
                'Refused: an ancestor directory is group- or world-writable.',
                409,
                code='unsafe_target_path',
            )
    _require_safe_dir(base, owner_only=False, allow_root=True)
    _require_safe_dir(kind_dir, owner_only=False)
    _require_safe_dir(home, owner_only=True)
    _require_safe_dir(secrets_dir, owner_only=True)


def _verify_existing_file(path: Path) -> bool:
    """Verify an existing secret file is a regular, owner-only 0600 file; return True if present."""
    if path.is_symlink():
        raise AppError('Refused: target secret path is a symbolic link.', 409, code='unsafe_target_path')
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(st.st_mode):
        raise AppError('Refused: target secret path is not a regular file.', 409, code='unsafe_target_path')
    if st.st_uid != os.geteuid() or (st.st_mode & 0o077):
        raise AppError(
            'Refused: existing target secret file is not owner-only (0600).',
            409,
            code='unsafe_target_path',
        )
    return True


def _verified_vigil_cli(home: Path) -> Path | None:
    """Return a safe, owner-owned non-symlink vigil CLI inside the Vigil home venv, if present."""
    venv_dir = home / 'venv'
    bin_dir = venv_dir / 'bin'
    cli_path = bin_dir / 'vigil'
    if not cli_path.exists() or cli_path.is_symlink():
        return None
    try:
        for directory in (venv_dir, bin_dir):
            _require_safe_dir(directory, owner_only=False)
        st = os.lstat(cli_path)
    except (AppError, OSError):
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid() or (st.st_mode & 0o022):
        return None
    return cli_path if os.access(cli_path, os.X_OK) else None


def is_windows_platform() -> bool:
    return os.name == 'nt'


def inspect_target(
    target_id: str,
    secret_name: str | None = None,
    *,
    data_home: Path | None = None,
) -> TargetSpec:
    """Validate and inspect a registered Vigil or Agent Instance target on POSIX."""
    kind, slug, sec = parse_target_id(target_id, secret_name)
    if is_windows_platform():
        raise AppError(
            'Local provider key handoff is unavailable on Windows until Windows ACL verification is implemented.',
            501,
            code='handoff_platform_unavailable',
        )
    base = _data_home(data_home)
    kind_dir = base / kind
    home = kind_dir / slug
    secrets_dir = home / 'secrets'
    _verify_ancestors(base, kind_dir, home, secrets_dir)

    markers = [home / 'vigil.toml'] if kind == 'vigil' else [home / 'config.json', home / 'install.json']
    if not any(m.is_file() and not m.is_symlink() for m in markers):
        raise AppError(
            f'Registered {kind} installation "{slug}" is incomplete or uninitialized.',
            404,
            code='target_not_found',
        )
    replaces = _verify_existing_file(secrets_dir / sec)
    cli_path = _verified_vigil_cli(home) if kind == 'vigil' else None
    delivery_mode = 'stdin-command' if cli_path is not None else 'private-file'
    pretty_kind = 'Vigil' if kind == 'vigil' else 'Agent Instance'
    return TargetSpec(
        target_id=f'{kind}:{slug}',
        kind=kind,
        slug=slug,
        secret_name=sec,
        label=f'{pretty_kind} ({slug})',
        home=home,
        secrets_dir=secrets_dir,
        delivery_mode=delivery_mode,
        cli_path=cli_path,
        replaces_existing=replaces,
    )


def _provider_label(row: dict) -> str:
    label = row.get('label')
    if isinstance(label, str) and label.strip():
        return label.strip()
    module = row.get('module', '')
    return _SERVICE_NAMES.get(module) or module.removeprefix('provider-') or 'AI provider'


def _connection_id(row: dict) -> str:
    return str(row.get('id') or row.get('instance_id') or row.get('module', '').removeprefix('provider-'))


def _lookup_env_secret(env_var: str, keys_file: dict[str, str], *, allow_ambient_env: bool) -> tuple[str | None, str]:
    file_val = keys_file.get(env_var)
    env_val = os.environ.get(env_var)
    if file_val and (env_val in (None, file_val) or credential_environment_source(env_var) == 'key-file'):
        return file_val, 'key-file'
    if allow_ambient_env and env_val:
        return env_val, 'environment'
    return None, 'environment' if env_val else 'missing'


def _resolve_static_secret(module: str, config: dict, *, allow_ambient_env: bool) -> tuple[str | None, str, str]:
    """Resolve an exportable static API key in memory only. Returns (secret_or_None, source, env_var)."""
    if module in INELIGIBLE_MODULES:
        return None, 'ineligible', ''
    raw = config.get(credential_field(module))
    keys_file = _read_keys(declared_shared_home() / 'keys.env')
    ref = re.fullmatch(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}', raw) if isinstance(raw, str) else None
    env_var = ref.group(1) if ref else ''
    if not raw:
        defaults = PROVIDER_ENV.get(module, ())
        env_var = next((name for name in defaults if keys_file.get(name)), '')
        if not env_var:
            env_var = next((name for name in defaults if os.environ.get(name)), '')
    if env_var:
        secret_val, source = _lookup_env_secret(env_var, keys_file, allow_ambient_env=allow_ambient_env)
        return secret_val, source, env_var
    if isinstance(raw, str) and raw.strip():
        allowed_env = {**os.environ, **keys_file} if allow_ambient_env else keys_file
        try:
            expanded = expand_environment(raw, environment=allowed_env)
        except ValueError:
            return None, 'environment' if '${' in raw else 'missing', ''
        if isinstance(expanded, str) and expanded.strip():
            return expanded, 'configuration', ''
    return None, 'missing', ''


def discover_connections(
    workspace: str | Path,
    target_label: str,
    *,
    preferred_provider: str | None = None,
    allow_ambient_env: bool = False,
) -> tuple[list[dict], list[dict]]:
    """Return non-sensitive (eligible_options, ineligible_notes) for the consent card."""
    cfg = load_config(str(workspace))
    eligible: list[dict] = []
    ineligible: list[dict] = []
    pref = (preferred_provider or '').strip().lower()

    for row in cfg.configured_connections:
        module = str(row.get('module') or '')
        cid = _connection_id(row)
        label = _provider_label(row)
        if not row.get('enabled', True):
            ineligible.append({'optionId': cid, 'providerLabel': label, 'reason': 'Connection is disabled.'})
            continue
        if module == 'provider-openai-chatgpt':
            ineligible.append({
                'optionId': cid,
                'providerLabel': label,
                'reason': f'Not shareable; sign in directly inside {target_label}.',
            })
            continue
        if module == 'provider-github-copilot':
            ineligible.append({
                'optionId': cid,
                'providerLabel': label,
                'reason': 'GitHub Copilot tokens are not shareable in v1.',
            })
            continue
        raw_cfg = row.get('config') if isinstance(row.get('config'), dict) else {}
        secret_val, source, env_var = _resolve_static_secret(module, raw_cfg, allow_ambient_env=allow_ambient_env)
        if not secret_val:
            reason = (
                f'Uses ambient environment variable {env_var}; excluded by default unless explicitly opted in.'
                if source == 'environment' and env_var
                else 'No exportable static API key is configured for this connection.'
            )
            ineligible.append({'optionId': cid, 'providerLabel': label, 'reason': reason})
            continue
        preview = key_preview(module, raw_cfg.get(credential_field(module)), env_var, configured=True) or {}
        masked = preview.get('masked') or '••••'
        matches_pref = bool(pref and (pref in module.lower() or pref in cid.lower() or pref in label.lower()))
        eligible.append({
            'optionId': cid,
            'module': module,
            'providerLabel': label,
            'credentialClass': 'static-api-key',
            'source': source,
            'envVar': env_var,
            'maskedPreview': masked,
            'preferred': matches_pref,
        })
    eligible.sort(key=lambda item: (0 if item['preferred'] else 1, item['providerLabel'].lower()))
    return eligible, ineligible


def resolve_secret_for_option(
    workspace: str | Path,
    option_id: str,
    *,
    allow_ambient_env: bool = False,
) -> tuple[str, str, str]:
    """Re-validate eligibility immediately before delivery and return (secret_value, provider_label, source)."""
    cfg = load_config(str(workspace))
    row = next((r for r in cfg.configured_connections if _connection_id(r) == option_id), None)
    if row is None or not row.get('enabled', True):
        raise AppError('The selected AI connection is disabled or no longer configured.', 409, code='provider_ineligible')
    module = str(row.get('module') or '')
    if module in INELIGIBLE_MODULES:
        raise AppError('Only exportable static API keys are eligible for handoff in v1.', 409, code='provider_ineligible')
    raw_cfg = row.get('config') if isinstance(row.get('config'), dict) else {}
    secret_val, source, _ = _resolve_static_secret(module, raw_cfg, allow_ambient_env=allow_ambient_env)
    allowed_sources = {'key-file', 'configuration'} | ({'environment'} if allow_ambient_env else set())
    if not secret_val or source not in allowed_sources:
        raise AppError('The selected AI connection no longer has an eligible static API key.', 409, code='provider_ineligible')
    return secret_val, _provider_label(row), source


def _deliver_private_file(spec: TargetSpec, secret_bytes: bytes) -> None:
    """Atomically write 0600 secret file inside verified secrets_dir using dir_fd + O_NOFOLLOW."""
    try:
        dir_fd = os.open(spec.secrets_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise AppError('Could not open target secrets directory safely.', 409, code='unsafe_target_path') from exc
    tmp_name = f'.handoff-{secrets.token_hex(12)}.tmp'
    created_tmp = False
    try:
        dir_st = os.fstat(dir_fd)
        if not stat.S_ISDIR(dir_st.st_mode) or dir_st.st_uid != os.geteuid() or (dir_st.st_mode & 0o077):
            raise AppError('Refused: target secrets directory failed owner-only verification.', 409, code='unsafe_target_path')
        try:
            existing_st = os.lstat(spec.secret_name, dir_fd=dir_fd)
        except FileNotFoundError:
            existing_st = None
        if existing_st is not None and (
            not stat.S_ISREG(existing_st.st_mode) or existing_st.st_uid != os.geteuid() or (existing_st.st_mode & 0o077)
        ):
            raise AppError('Refused: existing target secret failed owner-only verification.', 409, code='unsafe_target_path')

        fd = os.open(tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        created_tmp = True
        try:
            os.fchmod(fd, 0o600)
            view = memoryview(secret_bytes)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp_name, spec.secret_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created_tmp = False
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    except OSError as exc:
        raise AppError('Target secret write did not complete.', 502, code='handoff_delivery_failed') from exc
    finally:
        if created_tmp:
            try:
                os.unlink(tmp_name, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)


def _deliver_stdin_command(spec: TargetSpec, secret_bytes: bytes) -> None:
    """Deliver secret via target-owned Vigil CLI over private stdin (never in argv or env)."""
    assert spec.cli_path is not None
    if _verified_vigil_cli(spec.home) != spec.cli_path:
        raise AppError('Refused: target import command failed verification.', 409, code='unsafe_target_path')
    scrubbed_env = {
        k: v for k, v in os.environ.items()
        if k in {'PATH', 'HOME', 'USER', 'LANG', 'LC_ALL', 'XDG_DATA_HOME', 'XDG_CONFIG_HOME', 'TMPDIR'}
    }
    try:
        proc = subprocess.run(
            [str(spec.cli_path), '--home', str(spec.home), 'secret', spec.secret_name],
            input=secret_bytes,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=scrubbed_env,
            timeout=15,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HandoffUncertainError(
            'Target secret import command timed out; delivery outcome is unknown.',
            504,
            code='handoff_delivery_unknown',
        ) from exc
    except OSError as exc:
        raise AppError('Target secret import command could not be started.', 502, code='handoff_delivery_failed') from exc
    if proc.returncode != 0:
        raise AppError('Target secret import command rejected the credential write.', 502, code='handoff_delivery_failed')


def deliver_secret(spec: TargetSpec, secret_value: str) -> str:
    """Deliver static API key bytes via the target-owned seam; never log or echo secret bytes."""
    if not isinstance(secret_value, str) or not secret_value or '\x00' in secret_value:
        raise AppError('Invalid static API key value.', 400, code='provider_ineligible')
    payload = secret_value.encode('utf-8')
    if spec.delivery_mode == 'stdin-command' and spec.cli_path is not None:
        _deliver_stdin_command(spec, payload)
        return 'stdin-command'
    _deliver_private_file(spec, payload)
    return 'private-file'
