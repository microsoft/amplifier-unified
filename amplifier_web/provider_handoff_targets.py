"""Registered target seams and eligible static API key resolution for U-5 handoff.

Implements LH5 and LH6 of ``contracts/local-app-setup-handoff.v1.md``:
- Pure Option A one-time static API key copy with zero runtime coupling.
- Host-registered targets only (Vigil and Agent Instance in v1); never arbitrary paths
  and never agent-chosen secret names.
- Strict allowlist of exportable static API key provider modules read exclusively from
  Amplifier's trusted user-home configuration (never workspace-controlled YAML).
- POSIX-first (0700 dirs, 0600 private files, full ancestor symlink/permission checks,
  dir_fd + O_NOFOLLOW atomic writes); truthful unavailable on Windows.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import AppError
from .host.config import _read_keys as _read_keys_file, disabled_providers
from .session_files import amplifier_home
from .shared_settings import read_yaml

TARGET_KINDS = ('vigil', 'agent-instance')
_TARGET_SLUG_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
_PURE_ENV_REF_RE = re.compile(r'^\$\{([A-Z][A-Z0-9_]*)\}$')
_TEMP_NAME_RE = re.compile(r'^\.handoff-[0-9a-f]{16}\.tmp$')

# Target-owned fixed destination secret names (never chosen by an agent).
TARGET_SECRET_NAMES: dict[str, str] = {
    'vigil': 'model-key',
    'agent-instance': 'native-model-key',
}

# Strict v1 allowlist of exportable static API-key provider modules:
# module -> (provider_family, default_env_var)
ELIGIBLE_STATIC_API_KEY_MODULES: dict[str, tuple[str, str]] = {
    'provider-openai': ('openai', 'OPENAI_API_KEY'),
    'provider-anthropic': ('anthropic', 'ANTHROPIC_API_KEY'),
    'provider-gemini': ('gemini', 'GEMINI_API_KEY'),
    'provider-google': ('gemini', 'GEMINI_API_KEY'),
    'provider-xai': ('xai', 'XAI_API_KEY'),
    'provider-azure-openai': ('azure-openai', 'AZURE_OPENAI_API_KEY'),
    'provider-mistral': ('mistral', 'MISTRAL_API_KEY'),
    'provider-groq': ('groq', 'GROQ_API_KEY'),
    'provider-deepseek': ('deepseek', 'DEEPSEEK_API_KEY'),
    'provider-openrouter': ('openrouter', 'OPENROUTER_API_KEY'),
}

# Always-ineligible credential classes with specific owner disclosures (LH5).
EXPLICIT_INELIGIBLE_MODULES: dict[str, str] = {
    'provider-chatgpt-oauth': 'oauth',
    'provider-github-copilot': 'copilot',
}

# Defense-in-depth denylist for environment variable names that must never be exported.
_FORBIDDEN_ENV_SUBSTRINGS = (
    'GITHUB_TOKEN',
    'GH_TOKEN',
    'COPILOT',
    'OAUTH',
    'REFRESH',
    'ACCESS_TOKEN',
    'SESSION_TOKEN',
    'COOKIE',
)

_SUBPROCESS_TIMEOUT_SECONDS = 15.0


class HandoffUncertainError(Exception):
    """Raised when delivery may have reached the target but confirmation is uncertain."""

    def __init__(self, message: str, *, reason: str = 'delivery_uncertain') -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class TargetSpec:
    target_id: str
    kind: str
    slug: str
    display_name: str
    home_dir: Path
    secrets_dir: Path
    secret_name: str
    delivery_mode: str  # 'stdin-command' | 'private-file'
    replaces_existing: bool
    cli_path: Path | None = None


@dataclass(frozen=True)
class ResolvedCredential:
    option_id: str
    provider_label: str
    provider_family: str
    module: str
    source_kind: str  # 'keys_env' | 'configuration' | 'ambient_env'
    env_var: str | None
    preview: str
    credential_digest: str
    secret_value: str


def is_windows_platform() -> bool:
    return os.name == 'nt'


def _data_home(override: Path | None = None) -> Path:
    if override is not None:
        return override.expanduser()
    xdg = os.environ.get('XDG_DATA_HOME', '').strip()
    if xdg:
        return Path(xdg).expanduser()
    return Path.home() / '.local' / 'share'


def parse_target_id(target_id: str) -> tuple[str, str, str]:
    """Validate and parse a registered target ID (`vigil:<slug>` or `agent-instance:<slug>`)."""
    if not isinstance(target_id, str) or ':' not in target_id:
        raise AppError(
            'Target must be a registered target ID (<kind>:<slug>), never a filesystem path.',
            400,
            code='invalid_handoff_target',
        )
    if '/' in target_id or '\\' in target_id or '..' in target_id or '\x00' in target_id:
        raise AppError(
            'Target IDs cannot contain path separators or traversal segments.',
            400,
            code='invalid_handoff_target',
        )
    kind, slug = target_id.split(':', 1)
    if kind not in TARGET_KINDS:
        raise AppError(
            f'Unsupported handoff target kind {kind!r}. Registered v1 targets are Vigil and Agent Instance.',
            400,
            code='unregistered_handoff_target',
        )
    if slug in {'.', '..'} or not _TARGET_SLUG_RE.match(slug):
        raise AppError(
            f'Invalid {kind} target identifier {slug!r}.',
            400,
            code='invalid_handoff_target',
        )
    return kind, slug, TARGET_SECRET_NAMES[kind]


def _lstat_no_follow(path: Path) -> os.stat_result:
    try:
        return os.lstat(path)
    except OSError as exc:
        raise AppError(
            f'Registered target path is missing or inaccessible: {path.name}',
            404,
            code='handoff_target_not_found',
        ) from exc


def _verify_ancestors(target_dir: Path, *, strict_private_from: Path) -> None:
    """Verify every ancestor from '/' through target_dir against symlinks and unsafe permissions.

    - No component anywhere from '/' to target_dir may be a symlink.
    - No ancestor may be group- or world-writable (regardless of owner), except standard
      sticky shared directories (mode & S_ISVTX, such as /tmp) strictly above strict_private_from.
    - strict_private_from and everything below it must be owner-only (uid == euid, mode & 0o077 == 0).
    """
    if not target_dir.is_absolute():
        raise AppError('Target path must be absolute.', 400, code='invalid_handoff_target')
    euid = os.geteuid()
    strict_parts = strict_private_from.parts
    cur = Path(target_dir.anchor)
    for idx, part in enumerate(target_dir.parts):
        if idx == 0:
            cur = Path(part)
        else:
            cur = cur / part
        st = _lstat_no_follow(cur)
        if stat.S_ISLNK(st.st_mode):
            raise AppError(
                'Refusing credential handoff through a symlinked directory.',
                400,
                code='unsafe_target_permissions',
            )
        if not stat.S_ISDIR(st.st_mode):
            raise AppError(
                'Expected a directory in the registered target path.',
                400,
                code='unsafe_target_permissions',
            )
        mode = stat.S_IMODE(st.st_mode)
        in_strict_subtree = (
            len(cur.parts) >= len(strict_parts)
            and cur.parts[: len(strict_parts)] == strict_parts
        )
        if in_strict_subtree:
            if st.st_uid != euid:
                raise AppError(
                    'Refusing credential handoff into a target directory not owned by the current user.',
                    400,
                    code='unsafe_target_permissions',
                )
            if mode & 0o077:
                raise AppError(
                    'Refusing credential handoff into a group- or world-accessible target directory (requires 0700).',
                    400,
                    code='unsafe_target_permissions',
                )
        else:
            sticky_shared = bool(mode & stat.S_ISVTX) and st.st_uid == 0
            if (mode & 0o022) and not sticky_shared:
                raise AppError(
                    'Refusing credential handoff under a group- or world-writable ancestor directory.',
                    400,
                    code='unsafe_target_permissions',
                )


def _verify_existing_secret_file(secrets_dir: Path, secret_name: str) -> bool:
    """Return True if secret_name exists in secrets_dir after verifying no symlink and 0600 perms."""
    candidate = secrets_dir / secret_name
    try:
        st = os.lstat(candidate)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AppError(
            'Unable to inspect existing target credential file.',
            400,
            code='unsafe_target_permissions',
        ) from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise AppError(
            'Refusing credential handoff: target secret path is a symlink or non-regular file.',
            400,
            code='unsafe_target_permissions',
        )
    if st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) & 0o077):
        raise AppError(
            'Refusing credential handoff: existing target secret file is not owner-only (0600).',
            400,
            code='unsafe_target_permissions',
        )
    return True


def _verify_executable(path: Path) -> bool:
    """Verify a candidate target CLI executable is safe to run (no group/world write)."""
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    cur = Path(resolved.anchor)
    for idx, part in enumerate(resolved.parts):
        cur = Path(part) if idx == 0 else cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        mode = stat.S_IMODE(st.st_mode)
        sticky_shared = stat.S_ISDIR(st.st_mode) and bool(mode & stat.S_ISVTX) and st.st_uid == 0
        if (mode & 0o022) and not sticky_shared:
            return False
    try:
        st = os.stat(resolved)
    except OSError:
        return False
    if not stat.S_ISREG(st.st_mode) or not os.access(resolved, os.X_OK):
        return False
    if st.st_uid not in (0, os.geteuid()):
        return False
    return True


def _find_vigil_cli(home_dir: Path) -> Path | None:
    """Locate a verified Vigil CLI binary for stdin secret import."""
    candidates: list[Path] = [
        home_dir / 'venv' / 'bin' / 'vigil',
        Path.home() / '.local' / 'bin' / 'vigil',
    ]
    which = shutil.which('vigil')
    if which:
        candidates.append(Path(which))
    for candidate in candidates:
        if _verify_executable(candidate):
            return candidate
    return None


def inspect_target(target_id: str, *, data_home: Path | None = None) -> TargetSpec:
    """Validate and inspect a registered Vigil or Agent Instance target on POSIX."""
    kind, slug, sec = parse_target_id(target_id)
    if is_windows_platform():
        raise AppError(
            'Local provider key handoff is unavailable on Windows until Windows ACL verification is implemented.',
            501,
            code='handoff_platform_unavailable',
        )

    base = _data_home(data_home)
    if kind == 'vigil':
        home_dir = base / 'vigil' / slug
        marker_files = (home_dir / 'vigil.toml',)
        display_name = f'Vigil ({slug})'
    else:
        home_dir = base / 'agent-instance' / slug
        marker_files = (home_dir / 'install.json', home_dir / 'config.json')
        display_name = f'Agent Instance ({slug})'

    secrets_dir = home_dir / 'secrets'
    _verify_ancestors(secrets_dir, strict_private_from=home_dir)

    has_marker = False
    for marker in marker_files:
        try:
            st = os.lstat(marker)
            if not stat.S_ISLNK(st.st_mode) and stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid():
                has_marker = True
                break
        except FileNotFoundError:
            continue
    if not has_marker:
        raise AppError(
            f'Registered {kind} target {slug!r} is not initialized on this host.',
            404,
            code='handoff_target_not_found',
        )

    replaces = _verify_existing_secret_file(secrets_dir, sec)
    cli_path = _find_vigil_cli(home_dir) if kind == 'vigil' else None
    delivery_mode = 'stdin-command' if cli_path is not None else 'private-file'

    return TargetSpec(
        target_id=f'{kind}:{slug}',
        kind=kind,
        slug=slug,
        display_name=display_name,
        home_dir=home_dir,
        secrets_dir=secrets_dir,
        secret_name=sec,
        delivery_mode=delivery_mode,
        replaces_existing=replaces,
        cli_path=cli_path,
    )


def _is_forbidden_env_var(name: str) -> bool:
    upper = name.upper()
    return any(token in upper for token in _FORBIDDEN_ENV_SUBSTRINGS)


def _mask_secret(secret_value: str) -> str:
    """Return a minimal last-4 preview (never exposes full key or prefix)."""
    stripped = secret_value.strip()
    if len(stripped) < 8:
        return '••••'
    return f'••••{stripped[-4:]}'


def _credential_digest(
    option_id: str,
    module: str,
    source_kind: str,
    env_var: str | None,
    secret_value: str,
) -> str:
    material = f'{option_id}\0{module}\0{source_kind}\0{env_var or ""}\0{secret_value}'.encode('utf-8')
    return hashlib.sha256(material).hexdigest()


def _user_home_config() -> tuple[list[dict[str, Any]], set[str], dict[str, str]]:
    """Read provider connections & keys.env EXCLUSIVELY from Amplifier's user-home directory.

    Workspace `.amplifier/settings.yaml` and `settings.local.yaml` are deliberately excluded
    so an untrusted repository or agent cannot inject provider rows, labels, or env bindings.
    """
    home = amplifier_home()
    data = read_yaml(home / 'settings.yaml')
    config = data.get('config') if isinstance(data, dict) else None
    providers = config.get('providers') if isinstance(config, dict) else None
    rows = [row for row in providers if isinstance(row, dict)] if isinstance(providers, list) else []
    disabled = set(disabled_providers(data if isinstance(data, dict) else {}))
    keys_env = _read_keys_file(home / 'keys.env')
    return rows, disabled, keys_env


def _extract_provider_identity(row: dict[str, Any], index: int) -> tuple[str, str, str, dict[str, Any]]:
    module = str(row.get('module') or '').strip()
    config = row.get('config') if isinstance(row.get('config'), dict) else {}
    option_id = str(row.get('id') or f'{module}-{index}').strip()
    label = str(row.get('label') or config.get('label') or option_id).strip()
    return option_id, module, label, config


def _resolve_static_secret(
    module: str,
    config: dict[str, Any],
    keys_env: dict[str, str],
    *,
    include_ambient: bool,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (secret_value, source_kind, env_var, refusal_reason) for an allowlisted static key module."""
    _, default_env = ELIGIBLE_STATIC_API_KEY_MODULES[module]
    raw_value = config.get('api_key')

    if isinstance(raw_value, str) and raw_value.strip():
        stripped = raw_value.strip()
        if '${' in stripped:
            match = _PURE_ENV_REF_RE.match(stripped)
            if not match:
                return None, None, None, 'Composite or shell-expression secret references are ineligible for handoff.'
            env_name = match.group(1)
            if _is_forbidden_env_var(env_name):
                return None, None, env_name, f'Environment variable {env_name} is not an exportable static API key.'
            return _resolve_env_name(env_name, keys_env, include_ambient=include_ambient)
        return stripped, 'configuration', None, None

    if _is_forbidden_env_var(default_env):
        return None, None, default_env, f'Environment variable {default_env} is not an exportable static API key.'
    return _resolve_env_name(default_env, keys_env, include_ambient=include_ambient)


def _resolve_env_name(
    env_name: str,
    keys_env: dict[str, str],
    *,
    include_ambient: bool,
) -> tuple[str | None, str | None, str | None, str | None]:
    if env_name in keys_env and keys_env[env_name].strip():
        return keys_env[env_name].strip(), 'keys_env', env_name, None
    if include_ambient:
        ambient = os.environ.get(env_name, '').strip()
        if ambient:
            return ambient, 'ambient_env', env_name, None
    elif os.environ.get(env_name, '').strip():
        return (
            None,
            None,
            env_name,
            f'Found only in ambient process environment ({env_name}); excluded by default unless owner opts in.',
        )
    return None, None, env_name, 'No exportable static API key configured.'


def discover_connections(
    *,
    target_display_name: str,
    provider_family: str | None = None,
    include_ambient: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover non-sensitive eligible & ineligible user-home connections for owner consent."""
    rows, disabled_ids, keys_env = _user_home_config()
    family_filter = provider_family.strip().lower() if isinstance(provider_family, str) and provider_family.strip() else None

    eligible: list[dict[str, Any]] = []
    ineligible: list[dict[str, Any]] = []

    for idx, row in enumerate(rows):
        option_id, module, label, config = _extract_provider_identity(row, idx)
        if not module:
            continue
        if row.get('enabled') is False or option_id in disabled_ids or module in disabled_ids:
            ineligible.append({
                'optionId': option_id,
                'providerLabel': label,
                'module': module,
                'reason': 'Disabled provider connection.',
            })
            continue
        if module in EXPLICIT_INELIGIBLE_MODULES:
            kind = EXPLICIT_INELIGIBLE_MODULES[module]
            reason = (
                f'Not shareable; sign in directly inside {target_display_name}.'
                if kind == 'oauth'
                else 'Ineligible in v1 (GitHub Copilot tokens carry scope beyond inference).'
            )
            ineligible.append({
                'optionId': option_id,
                'providerLabel': label,
                'module': module,
                'reason': reason,
            })
            continue
        if module not in ELIGIBLE_STATIC_API_KEY_MODULES:
            ineligible.append({
                'optionId': option_id,
                'providerLabel': label,
                'module': module,
                'reason': 'Provider module is not an allowlisted static API key provider in v1.',
            })
            continue

        family, _ = ELIGIBLE_STATIC_API_KEY_MODULES[module]
        if family_filter and family != family_filter:
            continue

        secret_val, source_kind, env_var, refusal = _resolve_static_secret(
            module, config, keys_env, include_ambient=include_ambient,
        )
        if not secret_val or not source_kind:
            ineligible.append({
                'optionId': option_id,
                'providerLabel': label,
                'module': module,
                'reason': refusal or 'No exportable static API key configured.',
            })
            continue

        eligible.append({
            'optionId': option_id,
            'providerLabel': label,
            'providerFamily': family,
            'module': module,
            'sourceKind': source_kind,
            'envVar': env_var,
            'preview': _mask_secret(secret_val),
            'credentialDigest': _credential_digest(option_id, module, source_kind, env_var, secret_val),
        })

    return eligible, ineligible


def resolve_secret_for_option(
    option_id: str,
    *,
    include_ambient: bool = False,
) -> ResolvedCredential:
    """Re-validate and resolve the exact static API key immediately before delivery."""
    rows, disabled_ids, keys_env = _user_home_config()
    for idx, row in enumerate(rows):
        cur_id, module, label, config = _extract_provider_identity(row, idx)
        if cur_id != option_id:
            continue
        if row.get('enabled') is False or cur_id in disabled_ids or module in disabled_ids:
            raise AppError('Selected provider connection is disabled.', 409, code='credential_ineligible')
        if module in EXPLICIT_INELIGIBLE_MODULES:
            raise AppError(
                'Selected credential class is ineligible for static API key handoff.',
                409,
                code='credential_ineligible',
            )
        if module not in ELIGIBLE_STATIC_API_KEY_MODULES:
            raise AppError(
                'Selected provider module is not an allowlisted static API key provider.',
                409,
                code='credential_ineligible',
            )
        family, _ = ELIGIBLE_STATIC_API_KEY_MODULES[module]
        secret_val, source_kind, env_var, refusal = _resolve_static_secret(
            module, config, keys_env, include_ambient=include_ambient,
        )
        if not secret_val or not source_kind:
            raise AppError(
                refusal or 'Selected static API key is no longer available.',
                409,
                code='credential_unavailable',
            )
        return ResolvedCredential(
            option_id=cur_id,
            provider_label=label,
            provider_family=family,
            module=module,
            source_kind=source_kind,
            env_var=env_var,
            preview=_mask_secret(secret_val),
            credential_digest=_credential_digest(cur_id, module, source_kind, env_var, secret_val),
            secret_value=secret_val,
        )
    raise AppError(
        f'Selected provider connection {option_id!r} was not found in Amplifier user settings.',
        404,
        code='credential_not_found',
    )


def make_temp_filename(request_id: str) -> str:
    """Return a deterministic crash-recoverable temporary filename scoped to one requestId."""
    return f'.handoff-{hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:16]}.tmp'


def _open_verified_secrets_dir_fd(secrets_dir: Path, *, strict_private_from: Path) -> int:
    _verify_ancestors(secrets_dir, strict_private_from=strict_private_from)
    dir_flags = os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0) | getattr(os, 'O_NOFOLLOW', 0)
    dir_fd = os.open(str(secrets_dir), dir_flags)
    try:
        st = os.fstat(dir_fd)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or (stat.S_IMODE(st.st_mode) & 0o077):
            raise AppError(
                'Target secrets directory failed owner-only permission verification.',
                400,
                code='unsafe_target_permissions',
            )
        return dir_fd
    except Exception:
        os.close(dir_fd)
        raise


def _deliver_private_file(target: TargetSpec, secret_value: str, *, temp_name: str) -> None:
    """Atomically write secret_value as 0600 inside target.secrets_dir using dir_fd + O_NOFOLLOW."""
    if not _TEMP_NAME_RE.match(temp_name):
        raise AppError('Invalid handoff temporary filename.', 400, code='handoff_delivery_failed')

    dir_fd = _open_verified_secrets_dir_fd(target.secrets_dir, strict_private_from=target.home_dir)
    created_temp = False
    replaced = False
    try:
        # Re-verify existing destination under dir_fd before writing.
        try:
            dest_st = os.lstat(target.secret_name, dir_fd=dir_fd)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None:
            if stat.S_ISLNK(dest_st.st_mode) or not stat.S_ISREG(dest_st.st_mode):
                raise AppError(
                    'Refusing credential handoff: destination is a symlink or non-regular file.',
                    400,
                    code='unsafe_target_permissions',
                )
            if dest_st.st_uid != os.geteuid() or (stat.S_IMODE(dest_st.st_mode) & 0o077):
                raise AppError(
                    'Refusing credential handoff: destination is not owner-only (0600).',
                    400,
                    code='unsafe_target_permissions',
                )

        # Clean up any prior stale temp file with this exact name if present.
        try:
            os.unlink(temp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass

        file_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        file_fd = os.open(temp_name, file_flags, 0o600, dir_fd=dir_fd)
        created_temp = True
        try:
            os.fchmod(file_fd, 0o600)
            payload = (secret_value.rstrip('\r\n') + '\n').encode('utf-8')
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                written += os.write(file_fd, view[written:])
            os.fsync(file_fd)
        finally:
            os.close(file_fd)

        os.replace(temp_name, target.secret_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        replaced = True
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    except AppError:
        raise
    except OSError as exc:
        raise AppError(
            'Credential handoff could not write the target secret file.',
            500,
            code='handoff_delivery_failed',
        ) from exc
    finally:
        if created_temp and not replaced:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)


def cleanup_interrupted_temp_file(
    target_id: str,
    temp_name: str,
    *,
    data_home: Path | None = None,
) -> bool:
    """Safely unlink an interrupted .handoff-*.tmp file during crash/restart recovery."""
    if is_windows_platform() or not isinstance(temp_name, str) or not _TEMP_NAME_RE.match(temp_name):
        return False
    try:
        target = inspect_target(target_id, data_home=data_home)
    except AppError:
        return False
    try:
        dir_fd = _open_verified_secrets_dir_fd(target.secrets_dir, strict_private_from=target.home_dir)
    except (AppError, OSError):
        return False
    try:
        st = os.lstat(temp_name, dir_fd=dir_fd)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return False
        os.unlink(temp_name, dir_fd=dir_fd)
        return True
    except OSError:
        return False
    finally:
        os.close(dir_fd)


def _deliver_vigil_stdin(target: TargetSpec, secret_value: str) -> None:
    """Deliver secret_value to Vigil over private stdin (never argv or env)."""
    if target.cli_path is None or not _verify_executable(target.cli_path):
        raise AppError(
            'Vigil CLI executable failed verification before secret import.',
            500,
            code='handoff_cli_unavailable',
        )
    argv = [str(target.cli_path), '--home', str(target.home_dir), 'secret', target.secret_name]
    minimal_env = {
        'HOME': os.environ.get('HOME', str(Path.home())),
        'PATH': '/usr/local/bin:/usr/bin:/bin',
        'LANG': os.environ.get('LANG', 'C.UTF-8'),
    }
    if 'XDG_DATA_HOME' in os.environ:
        minimal_env['XDG_DATA_HOME'] = os.environ['XDG_DATA_HOME']
    try:
        proc = subprocess.run(
            argv,
            input=secret_value.rstrip('\r\n') + '\n',
            text=True,
            capture_output=True,
            timeout=_SUBPROCESS_TIMEOUT_SECONDS,
            env=minimal_env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise HandoffUncertainError(
            'Vigil secret import timed out; target state is uncertain.',
            reason='cli_timeout',
        ) from exc
    except OSError as exc:
        # Subprocess failed to start before reaching target — safe to report failed.
        raise AppError(
            'Failed to launch Vigil secret import command.',
            500,
            code='handoff_cli_failed',
        ) from exc

    if proc.returncode != 0:
        # Non-zero exit after launch is indeterminate: the target CLI may have written
        # before failing on post-write steps.
        raise HandoffUncertainError(
            f'Vigil secret import exited with status {proc.returncode}; target state is uncertain.',
            reason=f'cli_exit_{proc.returncode}',
        )


def deliver_secret(target: TargetSpec, secret_value: str, *, temp_name: str | None = None) -> None:
    """Deliver secret_value through the registered target-owned seam."""
    if is_windows_platform():
        raise AppError(
            'Local provider key handoff is unavailable on Windows.',
            501,
            code='handoff_platform_unavailable',
        )
    if target.delivery_mode == 'stdin-command':
        _deliver_vigil_stdin(target, secret_value)
    else:
        if not temp_name:
            raise AppError('Missing temporary filename for private-file delivery.', 500, code='handoff_delivery_failed')
        _deliver_private_file(target, secret_value, temp_name=temp_name)
