"""Registered target seams and eligible static API key resolution for U-5 handoff.

Implements LH5 and LH6 of ``contracts/local-app-setup-handoff.v1.md``:
- Pure Option A one-time static API key copy with zero runtime coupling.
- Host-registered targets only (Vigil and Agent Instance in v1); never arbitrary paths
  and never agent-chosen secret names.
- Strict allowlist of real Amplifier static API-key provider modules read exclusively
  from Amplifier's trusted user-home configuration (never workspace-controlled YAML).
- POSIX-first (0700 dirs, 0600 private files, full ancestor symlink/ownership/permission
  checks, dir_fd + O_NOFOLLOW writes with no-replace race guard); truthful unavailable on Windows.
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
from .host.config import _read_keys as _read_keys_file, provider_dropped
from .session_files import amplifier_home
from .setup import _SERVICE_NAMES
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

# Strict v1 allowlist of real Amplifier static API-key provider modules:
# module -> (provider_family, default_env_vars_in_priority_order)
ELIGIBLE_STATIC_API_KEY_MODULES: dict[str, tuple[str, tuple[str, ...]]] = {
    'provider-openai': ('openai', ('OPENAI_API_KEY',)),
    'provider-anthropic': ('anthropic', ('ANTHROPIC_API_KEY',)),
    'provider-gemini': ('gemini', ('GEMINI_API_KEY', 'GOOGLE_API_KEY')),
    'provider-azure-openai': ('azure-openai', ('AZURE_OPENAI_API_KEY', 'AZURE_OPENAI_KEY')),
    'provider-jev': ('jev', ('TYPESAFE_API_KEY',)),
}

# Always-ineligible credential classes with specific owner disclosures (LH5).
EXPLICIT_INELIGIBLE_MODULES: dict[str, str] = {
    'provider-openai-chatgpt': 'oauth',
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
    """Verify every ancestor from '/' through target_dir against symlinks, owner, and permissions.

    - No component anywhere from '/' to target_dir may be a symlink.
    - Every ancestor above strict_private_from must be owned by root or euid, and not
      group/world-writable unless it is a root-owned sticky directory (such as /tmp).
    - strict_private_from and everything below it must be owner-only (uid == euid, mode & 0o077 == 0).
    """
    if not target_dir.is_absolute():
        raise AppError('Target path must be absolute.', 400, code='invalid_handoff_target')
    euid = os.geteuid()
    strict_parts = strict_private_from.parts
    cur = Path(target_dir.anchor)
    for idx, part in enumerate(target_dir.parts):
        cur = Path(part) if idx == 0 else cur / part
        st = _lstat_no_follow(cur)
        label = cur.name or str(cur)
        if stat.S_ISLNK(st.st_mode):
            raise AppError(
                f'Refusing credential handoff through symlinked directory {label!r}.',
                400,
                code='unsafe_target_permissions',
            )
        if not stat.S_ISDIR(st.st_mode):
            raise AppError(
                f'Expected a directory in the registered target path at {label!r}.',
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
                    f'Refusing credential handoff into directory {label!r} not owned by the current user.',
                    400,
                    code='unsafe_target_permissions',
                )
            if mode & 0o077:
                raise AppError(
                    f'Refusing credential handoff into group- or world-accessible directory {label!r} (requires 0700).',
                    400,
                    code='unsafe_target_permissions',
                )
        else:
            if st.st_uid not in (0, euid):
                raise AppError(
                    f'Refusing credential handoff under ancestor directory {label!r} owned by another user.',
                    400,
                    code='unsafe_target_permissions',
                )
            sticky_shared = bool(mode & stat.S_ISVTX) and st.st_uid == 0
            if (mode & 0o022) and not sticky_shared:
                raise AppError(
                    f'Refusing credential handoff under group- or world-writable ancestor directory {label!r}.',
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
    """Verify a candidate target CLI executable is safe to run (owned by root/euid, no group/world write)."""
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    euid = os.geteuid()
    cur = Path(resolved.anchor)
    for idx, part in enumerate(resolved.parts):
        cur = Path(part) if idx == 0 else cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        if st.st_uid not in (0, euid):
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
    return st.st_uid in (0, euid)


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
    """Return a minimal last-4 preview for keys >= 16 chars (matches setup.py:104)."""
    stripped = secret_value.strip()
    if len(stripped) < 16:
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


def _user_home_config() -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, str]]:
    """Read provider connections & keys.env EXCLUSIVELY from Amplifier's user-home directory.

    Workspace `.amplifier/settings.yaml` and `settings.local.yaml` are deliberately excluded
    so an untrusted repository or agent cannot inject provider rows, labels, or env bindings.
    """
    home = amplifier_home()
    raw_data = read_yaml(home / 'settings.yaml')
    settings = raw_data if isinstance(raw_data, dict) else {}
    config = settings.get('config')
    providers = config.get('providers') if isinstance(config, dict) else None
    rows = [row for row in providers if isinstance(row, dict)] if isinstance(providers, list) else []
    keys_env = _read_keys_file(home / 'keys.env')
    return rows, settings, keys_env


def _iter_provider_rows(rows: list[dict[str, Any]]) -> list[tuple[str, str, str, dict[str, Any], dict[str, Any]]]:
    """Return uniquely-identified (option_id, module, label, config, raw_row) tuples using canonical identity."""
    raw_ids: list[str] = []
    for idx, row in enumerate(rows):
        module = str(row.get('module') or '').strip()
        canonical = str(row.get('id') or row.get('instance_id') or module.removeprefix('provider-') or f'provider-{idx}').strip()
        raw_ids.append(canonical)
    counts: dict[str, int] = {}
    for rid in raw_ids:
        counts[rid] = counts.get(rid, 0) + 1

    out: list[tuple[str, str, str, dict[str, Any], dict[str, Any]]] = []
    for idx, row in enumerate(rows):
        module = str(row.get('module') or '').strip()
        config = row.get('config') if isinstance(row.get('config'), dict) else {}
        base_id = raw_ids[idx]
        option_id = f'{base_id}#{idx}' if counts[base_id] > 1 else base_id
        explicit_label = str(row.get('label') or config.get('label') or '').strip()
        service_name = _SERVICE_NAMES.get(module) or ''
        label = explicit_label or service_name or base_id
        out.append((option_id, module, label, config, row))
    return out


def _resolve_env_candidates(
    env_names: tuple[str, ...],
    keys_env: dict[str, str],
    *,
    include_ambient: bool,
) -> tuple[str | None, str | None, str | None, str | None]:
    # 1) Prefer keys.env across all allowed default env names first.
    for env_name in env_names:
        if _is_forbidden_env_var(env_name):
            return None, None, env_name, f'Environment variable {env_name} is not an exportable static API key.'
        if env_name in keys_env and keys_env[env_name].strip():
            return keys_env[env_name].strip(), 'keys_env', env_name, None
    # 2) Check ambient env only if explicitly opted in by owner.
    ambient_found: str | None = None
    for env_name in env_names:
        val = os.environ.get(env_name, '').strip()
        if val:
            if include_ambient:
                return val, 'ambient_env', env_name, None
            ambient_found = ambient_found or env_name
    if ambient_found:
        return (
            None,
            None,
            ambient_found,
            f'Found only in ambient process environment ({ambient_found}); excluded by default unless owner opts in.',
        )
    return None, None, env_names[0] if env_names else None, 'No exportable static API key configured.'


def _resolve_static_secret(
    module: str,
    config: dict[str, Any],
    keys_env: dict[str, str],
    *,
    include_ambient: bool,
) -> tuple[str | None, str | None, str | None, str | None]:
    """Return (secret_value, source_kind, env_var, refusal_reason) for an allowlisted static key module."""
    _, default_envs = ELIGIBLE_STATIC_API_KEY_MODULES[module]
    raw_value = config.get('api_key')

    if isinstance(raw_value, str) and raw_value.strip():
        stripped = raw_value.strip()
        if '${' in stripped:
            match = _PURE_ENV_REF_RE.match(stripped)
            if not match:
                return None, None, None, 'Composite or shell-expression secret references are ineligible for handoff.'
            env_name = match.group(1)
            return _resolve_env_candidates((env_name,), keys_env, include_ambient=include_ambient)
        return stripped, 'configuration', None, None

    return _resolve_env_candidates(default_envs, keys_env, include_ambient=include_ambient)


def discover_connections(
    *,
    target_display_name: str,
    provider_family: str | None = None,
    include_ambient: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Discover non-sensitive eligible & ineligible user-home connections for owner consent."""
    rows, user_settings, keys_env = _user_home_config()
    family_filter = provider_family.strip().lower() if isinstance(provider_family, str) and provider_family.strip() else None

    eligible: list[dict[str, Any]] = []
    ineligible: list[dict[str, Any]] = []

    for option_id, module, label, config, row in _iter_provider_rows(rows):
        if not isinstance(row.get('module'), str) or not module:
            continue
        if row.get('enabled') is False or provider_dropped(row, user_settings):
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
    rows, user_settings, keys_env = _user_home_config()
    for cur_id, module, label, config, row in _iter_provider_rows(rows):
        if cur_id != option_id:
            continue
        if not isinstance(row.get('module'), str) or not module:
            raise AppError('Selected provider connection is malformed.', 409, code='credential_ineligible')
        if row.get('enabled') is False or provider_dropped(row, user_settings):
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
    try:
        dir_fd = os.open(str(secrets_dir), dir_flags)
    except OSError as exc:
        raise AppError(
            'Unable to open target secrets directory for verification.',
            500,
            code='handoff_delivery_failed',
        ) from exc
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


def _deliver_private_file(target: TargetSpec, secret_value: str, *, temp_name: str, allow_replace: bool) -> bool:
    """Atomically write secret_value as 0600 inside target.secrets_dir using dir_fd + O_NOFOLLOW.

    When allow_replace is False, uses atomic os.link + os.unlink so a file created concurrently
    between consent and delivery is never silently overwritten.
    Returns True iff no temporary file remains (renamed away or confirmed unlinked/absent).
    """
    if not _TEMP_NAME_RE.match(temp_name):
        raise AppError('Invalid handoff temporary filename.', 400, code='handoff_delivery_failed')

    dir_fd = _open_verified_secrets_dir_fd(target.secrets_dir, strict_private_from=target.home_dir)
    created_temp = False
    committed = False
    temp_cleaned = True
    try:
        try:
            dest_st = os.lstat(target.secret_name, dir_fd=dir_fd)
        except FileNotFoundError:
            dest_st = None
        if dest_st is not None:
            if not allow_replace:
                raise AppError(
                    'Refusing credential handoff: target secret appeared after consent was shown without replacement disclosure.',
                    409,
                    code='handoff_state_changed',
                )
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

        try:
            os.unlink(temp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            pass

        file_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
        file_fd = os.open(temp_name, file_flags, 0o600, dir_fd=dir_fd)
        created_temp = True
        temp_cleaned = False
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

        if allow_replace:
            os.replace(temp_name, target.secret_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            committed = True
            temp_cleaned = True
        else:
            try:
                os.link(temp_name, target.secret_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                committed = True
            except FileExistsError as exc:
                raise AppError(
                    'Refusing credential handoff: target secret appeared concurrently without replacement disclosure.',
                    409,
                    code='handoff_state_changed',
                ) from exc
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
                temp_cleaned = True
            except FileNotFoundError:
                temp_cleaned = True
            except OSError:
                temp_cleaned = False
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
        return temp_cleaned
    except AppError as exc:
        if created_temp and not committed:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
                temp_cleaned = True
            except FileNotFoundError:
                temp_cleaned = True
            except OSError:
                temp_cleaned = False
        exc.temp_cleaned = temp_cleaned  # type: ignore[attr-defined]
        raise
    except OSError as exc:
        if created_temp and not committed:
            try:
                os.unlink(temp_name, dir_fd=dir_fd)
                temp_cleaned = True
            except FileNotFoundError:
                temp_cleaned = True
            except OSError:
                temp_cleaned = False
        err = AppError(
            'Credential handoff could not write the target secret file.',
            500,
            code='handoff_delivery_failed',
        )
        err.temp_cleaned = temp_cleaned  # type: ignore[attr-defined]
        raise err from exc
    finally:
        if created_temp and not committed and not temp_cleaned:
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
    """Safely unlink an interrupted .handoff-*.tmp file during crash/restart recovery.

    Returns True when the file was removed OR confirmed absent; returns False on any
    transient/permission error so startup recovery retains retry metadata.
    """
    if is_windows_platform() or not isinstance(temp_name, str) or not _TEMP_NAME_RE.match(temp_name):
        return True
    try:
        target = inspect_target(target_id, data_home=data_home)
    except AppError as exc:
        return exc.code == 'handoff_target_not_found'
    try:
        dir_fd = _open_verified_secrets_dir_fd(target.secrets_dir, strict_private_from=target.home_dir)
    except (AppError, OSError):
        return False
    try:
        try:
            st = os.lstat(temp_name, dir_fd=dir_fd)
        except FileNotFoundError:
            return True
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
        raise AppError(
            'Failed to launch Vigil secret import command.',
            500,
            code='handoff_cli_failed',
        ) from exc

    if proc.returncode != 0:
        raise HandoffUncertainError(
            f'Vigil secret import exited with status {proc.returncode}; target state is uncertain.',
            reason=f'cli_exit_{proc.returncode}',
        )


def deliver_secret(
    target: TargetSpec,
    secret_value: str,
    *,
    temp_name: str | None = None,
    allow_replace: bool = False,
) -> bool:
    """Deliver secret_value through the registered target-owned seam.

    Returns True iff no temporary file remains on disk (or no temp file was used).
    """
    if is_windows_platform():
        raise AppError(
            'Local provider key handoff is unavailable on Windows.',
            501,
            code='handoff_platform_unavailable',
        )
    if target.delivery_mode == 'stdin-command':
        _deliver_vigil_stdin(target, secret_value)
        return True
    if not temp_name:
        raise AppError('Missing temporary filename for private-file delivery.', 500, code='handoff_delivery_failed')
    return _deliver_private_file(target, secret_value, temp_name=temp_name, allow_replace=allow_replace)
