"""Host-owned Unix-socket Amplifier Reach bridge and bounded EE3 staging/export for Sandbox VMs.

Keeps disposable Sandbox VMs out of the everyday Computers picker (EE1), enforces
fail-closed socket ownership/permissions and browser-only method allowlists over
``httpx.AsyncHTTPTransport(uds=...)``, and bounds workspace file staging and guest
artifact export under EE3 (no ambient credentials, no symlinks, no overwrites).
"""
from __future__ import annotations

from contextlib import contextmanager, suppress
from dataclasses import dataclass
import base64
import hashlib
import inspect
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Sequence
import uuid

import httpx

from .errors import AppError

DEFAULT_TARGET_PORT = 7331
MAX_RESPONSE_BYTES = 16 * 1024 * 1024  # 16 MiB
MAX_STAGED_FILES = 64
MAX_EXPORT_FILES = 32
MAX_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB (matches sandbox_computer.transfer.MAX_BYTES)
MAX_STAGE_TOTAL_BYTES = 32 * 1024 * 1024  # 32 MiB
MAX_EXPORT_TOTAL_BYTES = 32 * 1024 * 1024  # 32 MiB

_DEVICE_ID_RE = re.compile(r"^[!-~]{1,200}$")
_STAGE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,47}$")
_EXPORT_RUN_DIR_RE = re.compile(r"^(?:[A-Za-z0-9._-]{1,32}-)?run-[0-9a-f]{12}$")
_METHOD_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
_BROWSER_METHOD_RE = re.compile(r"^browser\.[a-z][a-z0-9_]*$")

_ALLOWED_ACCESS_MODES = frozenset({"browser-only", "full-computer"})
_ALLOWED_NETWORK_POLICIES = frozenset({"none", "internet-only"})
_HARDWARE_ACCELERATORS = frozenset({"hvf", "kvm", "whpx"})

# Methods allowed when access_mode == "browser-only" (fail-closed allowlist).
# Matches Reach v0.6.10 wire contract: interrupt dispatches control.stop.
_BROWSER_ONLY_EXACT_METHODS = frozenset({
    "caller.readiness",
    "system.info",
    "system.capabilities",
    "control.stop",
    "control.status",
})

# Strict EE3 credential/secret path denylist for workspace staging.
_FORBIDDEN_STAGE_SEGMENTS = frozenset({
    ".git",
    ".ssh",
    ".aws",
    ".gnupg",
    ".kube",
    ".azure",
    ".gcp",
})

_FORBIDDEN_STAGE_FILENAMES = frozenset({
    ".env",
    ".envrc",
    ".git-credentials",
    "keys.env",
    ".netrc",
    ".npmrc",
    ".pypirc",
    ".htpasswd",
    "credentials.json",
    "secrets.json",
    "secrets.yaml",
    "secrets.yml",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
    "known_hosts",
    "authorized_keys",
    "local-connection.json",
})

_FORBIDDEN_STAGE_PREFIXES = (
    ".env.",
    "id_rsa",
    "id_dsa",
    "id_ecdsa",
    "id_ed25519",
)

_FORBIDDEN_STAGE_SUFFIXES = (
    ".env",
    ".pem",
    ".key",
    ".p12",
    ".pfx",
    ".jks",
    ".keystore",
    ".kdbx",
    ".ovpn",
    ".age",
)

_FORBIDDEN_STAGE_SUBSTRINGS = (
    "secret",
)


def derive_vm_isolated(
    *,
    accelerator: str | None = None,
    spec: Any = None,
    vm_isolated: bool | None = None,
) -> bool:
    """Derive strict EE3 hardware-virtualized VM isolation (never True for software emulation/tcg)."""
    raw_accel: Any = accelerator
    if raw_accel is None and spec is not None:
        raw_accel = spec.get("accelerator") if isinstance(spec, Mapping) else getattr(spec, "accelerator", None)
    norm_accel = str(raw_accel).strip().lower() if isinstance(raw_accel, str) and raw_accel.strip() else None

    if vm_isolated is not None:
        if type(vm_isolated) is not bool:
            raise ValueError("vm_isolated must be a boolean.")
        if vm_isolated is True and norm_accel is not None and norm_accel not in _HARDWARE_ACCELERATORS:
            raise ValueError(
                f"Accelerator {norm_accel!r} does not satisfy hardware-virtualized vm_isolated=True."
            )
        return vm_isolated

    return norm_accel in _HARDWARE_ACCELERATORS


def _validate_positive_finite(value: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{label} must be a positive finite number.")
    return float(value)


def _validate_device_id(value: str) -> str:
    if not isinstance(value, str) or not _DEVICE_ID_RE.fullmatch(value):
        raise ValueError("device_id must be 1..200 printable ASCII characters with no whitespace.")
    return value


def _validate_token(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or any(ord(ch) <= 32 or ord(ch) >= 127 for ch in value)
    ):
        raise ValueError("token must be a non-empty printable ASCII secret with no whitespace.")
    return value


def _validate_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        raise ValueError(f"target_port must be an integer between 1 and 65535; got {port!r}.")
    return port


def _redact_secret(text: str, secret: str) -> str:
    if not text or not secret:
        return text
    return text.replace(secret, "[redacted]")


def validate_bridge_socket(socket_path: Path | str) -> Path:
    """Verify ``socket_path`` is an absolute, non-symlink, private Unix domain socket owned by this user."""
    raw = str(socket_path)
    if not raw or "\x00" in raw:
        raise ValueError("Bridge socket path must be a non-empty path without NUL bytes.")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Bridge socket path must be an absolute normalized path.")
    try:
        info = path.lstat()
    except OSError as exc:
        raise ValueError(f"Bridge socket is unavailable: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("Bridge socket path must not be a symbolic link.")
    is_sock = getattr(stat, "S_ISSOCK", None)
    if not callable(is_sock) or not is_sock(info.st_mode):
        raise ValueError("Bridge socket path must refer to a Unix domain socket.")
    if hasattr(os, "getuid"):
        if info.st_uid != os.getuid():
            raise ValueError("Bridge socket must be owned by the current user.")
        if info.st_mode & 0o077:
            raise ValueError(
                f"Bridge socket must have private permissions (no group/other access); got {stat.S_IMODE(info.st_mode):04o}."
            )
    return path


def _mcp_content(value: Any) -> list[dict[str, Any]]:
    """Mirror Amplifier Reach's MCP content extraction without flattening typed images."""
    images: list[dict[str, Any]] = []

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            if "base64" in item and ("mime_type" in item or "media_type" in item):
                images.append({
                    "type": "image",
                    "data": item["base64"],
                    "mimeType": item.get("mime_type", item.get("media_type")),
                })
                return {k: v for k, v in item.items() if k != "base64"}
            return {k: walk(v) for k, v in item.items()}
        if isinstance(item, list):
            return [walk(v) for v in item]
        return item

    compact = walk(value)
    return [{"type": "text", "text": json.dumps(compact, default=str)}, *images]


def _wrap_mcp_result(value: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {
        "isError": is_error,
        "content": _mcp_content(value),
        "structuredContent": value,
    }


def _check_method_allowed(method: str, *, access_mode: str) -> str:
    if not isinstance(method, str) or not _METHOD_RE.fullmatch(method):
        raise AppError("Computer method must be a valid dotted identifier.", 400, code="invalid_method")
    if method == "caller.handoff":
        raise AppError(
            "Guest browser bridge does not expose setup handoff credentials.",
            403,
            code="access_denied",
        )
    if access_mode == "browser-only":
        if method in _BROWSER_ONLY_EXACT_METHODS or _BROWSER_METHOD_RE.fullmatch(method):
            return method
        raise AppError(
            f"Method {method!r} is not permitted on a browser-only Sandbox VM bridge.",
            403,
            code="access_denied",
        )
    return method


def _validate_session_id(value: str | None) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > 200
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise ValueError("session_id must be a non-empty string up to 200 characters without control characters.")
    return value


class GuestReachBridge:
    """Host-owned HTTP-over-UDS client for an Amplifier Reach helper inside a Sandbox VM."""

    def __init__(
        self,
        *,
        device_id: str,
        socket_path: Path | str,
        token: str,
        target_port: int = DEFAULT_TARGET_PORT,
        instance_id: str | None = None,
        owner: str | None = None,
        state_root: Path | str | None = None,
        generation: int | None = None,
        access_mode: str = "browser-only",
        browser_ready: bool = False,
        vm_isolated: bool = False,
        session_id: str | None = None,
        disposable: bool = True,
        network_policy: str = "internet-only",
        name: str = "Amplifier's own computer",
        transfer_fn: Callable[..., Any] | None = None,
        upload_fn: Callable[[Path, str], Any] | None = None,
        export_fn: Callable[[str], Any] | None = None,
        close_fn: Callable[[], Any] | None = None,
    ) -> None:
        self.device_id = _validate_device_id(device_id)
        self.socket_path = validate_bridge_socket(socket_path)
        self._token = _validate_token(token)
        self.target_port = _validate_port(target_port)
        if access_mode not in _ALLOWED_ACCESS_MODES:
            raise ValueError(f"Unsupported access_mode: {access_mode!r}")
        if network_policy not in _ALLOWED_NETWORK_POLICIES:
            raise ValueError(f"Unsupported network_policy: {network_policy!r}")
        if type(browser_ready) is not bool:
            raise ValueError("browser_ready must be a boolean.")
        if type(vm_isolated) is not bool:
            raise ValueError("vm_isolated must be a boolean.")
        if type(disposable) is not bool:
            raise ValueError("disposable must be a boolean.")
        self.instance_id = str(instance_id) if instance_id is not None else None
        self.owner = str(owner) if owner is not None else None
        self.state_root = Path(state_root) if state_root is not None else None
        self.generation = generation
        self.access_mode = access_mode
        self.browser_ready = browser_ready
        self.vm_isolated = vm_isolated
        self.session_id = _validate_session_id(session_id)
        self.disposable = disposable
        self.network_policy = network_policy
        self.name = str(name or "Amplifier's own computer")
        self.transfer_fn = transfer_fn
        self._upload_fn = upload_fn
        self._export_fn = export_fn
        self._close_fn = close_fn

    def __repr__(self) -> str:
        # Never expose self._token in logs, tracebacks, or repr().
        return (
            f"GuestReachBridge(device_id={self.device_id!r}, socket_path={str(self.socket_path)!r}, "
            f"target_port={self.target_port!r}, instance_id={self.instance_id!r}, "
            f"access_mode={self.access_mode!r}, browser_ready={self.browser_ready!r}, "
            f"vm_isolated={self.vm_isolated!r}, session_id={self.session_id!r}, "
            f"disposable={self.disposable!r}, network_policy={self.network_policy!r})"
        )

    def summary(self) -> dict[str, Any]:
        """Return non-sensitive metadata for read-only surface projection."""
        return {
            "deviceId": self.device_id,
            "instanceId": self.instance_id,
            "name": self.name,
            "accessMode": self.access_mode,
            "browserReady": self.browser_ready,
            "vmIsolated": self.vm_isolated,
            "sessionId": self.session_id,
            "disposable": self.disposable,
            "networkPolicy": self.network_policy,
        }

    def validate_socket(self) -> Path:
        return validate_bridge_socket(self.socket_path)

    def socket_ready(self) -> bool:
        """Pure passive lstat check (zero network I/O)."""
        try:
            validate_bridge_socket(self.socket_path)
            return True
        except ValueError:
            return False

    def close(self) -> None:
        if callable(self._close_fn):
            self._close_fn()

    def upload_transfer_fn(self) -> Callable[[Path, str], Any] | None:
        """Return a ``(host_file, guest_path) -> result`` uploader when configured."""
        if callable(self._upload_fn):
            return self._upload_fn
        if callable(self.transfer_fn):
            fn = self.transfer_fn
            if _looks_like_sandbox_lib_transfer(fn):
                if not self.instance_id or not self.owner:
                    raise ValueError("instance_id and owner are required for sandbox_computer.lib.transfer.")
                instance_id, owner = self.instance_id, self.owner
                state_root, generation = self.state_root, self.generation
                return lambda host_file, guest_path: fn(
                    instance_id,
                    "upload",
                    guest_path,
                    owner,
                    source=host_file,
                    state_root=state_root,
                    generation=generation,
                )
            return lambda host_file, guest_path: fn("upload", guest_path, host_file)
        return None

    def export_transfer_fn(self) -> Callable[[str], Any] | None:
        """Return a ``(guest_path) -> bytes | dict`` exporter when configured."""
        if callable(self._export_fn):
            return self._export_fn
        if callable(self.transfer_fn):
            fn = self.transfer_fn
            if _looks_like_sandbox_lib_transfer(fn):
                if not self.instance_id or not self.owner:
                    raise ValueError("instance_id and owner are required for sandbox_computer.lib.transfer.")
                instance_id, owner = self.instance_id, self.owner
                state_root, generation = self.state_root, self.generation
                return lambda guest_path: fn(
                    instance_id,
                    "export",
                    guest_path,
                    owner,
                    state_root=state_root,
                    generation=generation,
                )
            return lambda guest_path: fn("export", guest_path, None)
        return None

    def _prepare_post_request(
        self,
        method: str,
        params: Mapping[str, Any] | None,
        *,
        request_id: str | None,
        timeout: float,
    ) -> tuple[float, Path, dict[str, Any], str, dict[str, str]]:
        validated_timeout = _validate_positive_finite(timeout, "timeout")
        try:
            sock = self.validate_socket()
        except ValueError as exc:
            raise AppError(
                _redact_secret(str(exc), self._token),
                409,
                code="guest_bridge_unavailable",
            ) from None
        body = {
            "method": method,
            "params": dict(params) if isinstance(params, Mapping) else {},
            "request_id": request_id or uuid.uuid4().hex,
        }
        host_header = f"127.0.0.1:{self.target_port}"
        headers = {
            "Host": host_header,
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        return validated_timeout, sock, body, host_header, headers

    @staticmethod
    def _check_content_length(response: httpx.Response) -> None:
        content_length = response.headers.get("content-length")
        if content_length is None:
            return
        try:
            declared = int(content_length.strip())
        except ValueError:
            declared = -1
        if declared > MAX_RESPONSE_BYTES:
            raise AppError(
                "Guest Reach response exceeded maximum allowed size.",
                502,
                code="response_too_large",
            )

    @staticmethod
    def _decode_json_body(raw_bytes: bytes, status_code: int) -> Any:
        try:
            return json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise AppError(
                f"Guest Reach returned invalid JSON (HTTP {status_code}).",
                502,
                code="invalid_guest_response",
            ) from None

    def _raise_transport_error(self, exc: Exception, *, method: str, timeout: float) -> None:
        if isinstance(exc, httpx.TimeoutException):
            raise AppError(
                f"Guest Reach request {method!r} timed out after {timeout:g}s.",
                504,
                code="guest_bridge_timeout",
            ) from None
        safe_detail = _redact_secret(str(exc) or type(exc).__name__, self._token)
        prefix = "Guest Reach transport error" if isinstance(exc, httpx.HTTPError) else "Guest Reach socket error"
        raise AppError(
            f"{prefix}: {safe_detail}",
            502,
            code="guest_bridge_transport_error",
        ) from None

    async def _post_call(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, Any]:
        validated_timeout, sock, body, host_header, headers = self._prepare_post_request(
            method, params, request_id=request_id, timeout=timeout
        )
        transport = httpx.AsyncHTTPTransport(uds=str(sock))
        try:
            async with httpx.AsyncClient(
                transport=transport,
                base_url=f"http://{host_header}",
                timeout=httpx.Timeout(validated_timeout),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                async with client.stream("POST", "/call", json=body, headers=headers) as response:
                    self._check_content_length(response)
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_RESPONSE_BYTES:
                            raise AppError(
                                "Guest Reach response exceeded maximum allowed size.",
                                502,
                                code="response_too_large",
                            )
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
                    status_code = response.status_code
        except AppError:
            raise
        except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
            self._raise_transport_error(exc, method=method, timeout=validated_timeout)
        return status_code, self._decode_json_body(raw_bytes, status_code)

    def _post_call_sync(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        timeout: float = 30.0,
    ) -> tuple[int, Any]:
        validated_timeout, sock, body, host_header, headers = self._prepare_post_request(
            method, params, request_id=request_id, timeout=timeout
        )
        transport = httpx.HTTPTransport(uds=str(sock))
        try:
            with httpx.Client(
                transport=transport,
                base_url=f"http://{host_header}",
                timeout=httpx.Timeout(validated_timeout),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                with client.stream("POST", "/call", json=body, headers=headers) as response:
                    self._check_content_length(response)
                    chunks: list[bytes] = []
                    total = 0
                    for chunk in response.iter_bytes():
                        total += len(chunk)
                        if total > MAX_RESPONSE_BYTES:
                            raise AppError(
                                "Guest Reach response exceeded maximum allowed size.",
                                502,
                                code="response_too_large",
                            )
                        chunks.append(chunk)
                    raw_bytes = b"".join(chunks)
                    status_code = response.status_code
        except AppError:
            raise
        except (httpx.TimeoutException, httpx.HTTPError, OSError) as exc:
            self._raise_transport_error(exc, method=method, timeout=validated_timeout)
        return status_code, self._decode_json_body(raw_bytes, status_code)

    def _error_envelope(self, status_code: int, parsed: Any) -> dict[str, Any]:
        err = parsed.get("error") if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict) else {}
        code = str(err.get("code") or f"http_{status_code}")
        message = _redact_secret(
            str(err.get("message") or f"Guest Reach rejected request (HTTP {status_code})."),
            self._token,
        )
        detail = {"code": code, "message": message}
        return _wrap_mcp_result(detail, is_error=True)

    async def call_method(
        self,
        method: str,
        params: Mapping[str, Any] | None = None,
        *,
        request_id: str | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        """Dispatch one validated Reach method over UDS and return an MCP-compatible envelope."""
        checked = _check_method_allowed(method, access_mode=self.access_mode)
        if checked == "caller.readiness":
            readiness = await self.probe_readiness(timeout=timeout)
            return _wrap_mcp_result(readiness, is_error=False)
        status_code, parsed = await self._post_call(
            checked,
            params,
            request_id=request_id,
            timeout=timeout,
        )
        if status_code != 200:
            return self._error_envelope(status_code, parsed)
        return _wrap_mcp_result(parsed, is_error=False)

    async def interrupt(self, scope: str = "device", *, timeout: float = 10.0) -> dict[str, Any]:
        """Cancel active work on the guest Reach helper via Reach v0.6.10 ``control.stop``."""
        if not isinstance(scope, str) or not scope.strip() or len(scope) > 256:
            raise AppError("Interrupt scope must be a non-empty string.", 400, code="invalid_scope")
        status_code, parsed = await self._post_call(
            "control.stop",
            {"scope": scope},
            timeout=timeout,
        )
        if status_code != 200:
            return self._error_envelope(status_code, parsed)
        return _wrap_mcp_result(parsed, is_error=False)

    def _finalize_readiness(
        self,
        info_status: int,
        info: Any,
        caps_status: int,
        caps: Any,
        profiles: list[Any],
    ) -> dict[str, Any]:
        if info_status != 200 or not isinstance(info, dict):
            self.browser_ready = False
            raise AppError(
                "Guest Reach helper did not return a valid system.info response.",
                409,
                code="guest_bridge_unavailable",
            )
        protocol = info.get("protocol")
        if isinstance(protocol, dict) and protocol:
            if protocol.get("name") != "amplifier-reach" or protocol.get("version") != 1:
                self.browser_ready = False
                raise AppError(
                    "Guest Reach helper reported an incompatible protocol version.",
                    409,
                    code="incompatible_helper",
                )
        if caps_status != 200 or not isinstance(caps, dict):
            self.browser_ready = False
            raise AppError(
                "Guest Reach helper did not return a valid system.capabilities response.",
                409,
                code="guest_bridge_unavailable",
            )
        effective_info = dict(info)
        effective_caps = dict(caps)
        if self.access_mode == "browser-only":
            effective_info["access_mode"] = "browser-only"
            effective_caps["access_mode"] = "browser-only"
        browser_caps = effective_caps.get("browser") if isinstance(effective_caps.get("browser"), dict) else {}
        browser_available = browser_caps.get("available")
        observed_browser_ready = browser_available is True
        self.browser_ready = observed_browser_ready
        issues: list[dict[str, Any]] = []
        if browser_available is False:
            issues.append({
                "code": "browser_unavailable",
                "message": "Browser automation is unavailable inside the Sandbox VM.",
            })
        elif not observed_browser_ready:
            issues.append({
                "code": "browser_readiness_unconfirmed",
                "message": "Guest Reach helper did not confirm browser automation readiness.",
            })
        return {
            "status": "needs_setup" if issues else "connected",
            "ready": not issues,
            "device": effective_info,
            "capabilities": effective_caps,
            "profiles": profiles,
            "issues": issues,
            "target_verified": False,
        }

    async def probe_readiness(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Query guest ``system.info`` and ``system.capabilities`` over UDS and update observed ``browser_ready``."""
        try:
            info_status, info = await self._post_call("system.info", {}, timeout=timeout)
            caps_status, caps = await self._post_call("system.capabilities", {}, timeout=timeout)
        except AppError:
            self.browser_ready = False
            raise
        profiles: list[Any] = []
        with suppress(AppError):
            prof_status, prof_raw = await self._post_call("browser.profiles", {}, timeout=timeout)
            if prof_status == 200 and isinstance(prof_raw, list):
                profiles = prof_raw
        return self._finalize_readiness(info_status, info, caps_status, caps, profiles)

    def probe_readiness_sync(self, *, timeout: float = 10.0) -> dict[str, Any]:
        """Synchronous UDS readiness probe safe to call from sync contexts or inside an active event loop."""
        try:
            info_status, info = self._post_call_sync("system.info", {}, timeout=timeout)
            caps_status, caps = self._post_call_sync("system.capabilities", {}, timeout=timeout)
        except AppError:
            self.browser_ready = False
            raise
        profiles: list[Any] = []
        with suppress(AppError):
            prof_status, prof_raw = self._post_call_sync("browser.profiles", {}, timeout=timeout)
            if prof_status == 200 and isinstance(prof_raw, list):
                profiles = prof_raw
        return self._finalize_readiness(info_status, info, caps_status, caps, profiles)


def _looks_like_sandbox_lib_transfer(fn: Callable[..., Any]) -> bool:
    try:
        params = list(inspect.signature(fn).parameters)
    except (TypeError, ValueError):
        return False
    return len(params) >= 4 and params[1] == "direction" and params[2] == "guest_path"


@dataclass
class GuestReachAttachment:
    """Lifecycle handle owning a Sandbox ``ReachBridge`` registered on ``Computers``."""

    computers: Any
    bridge: GuestReachBridge
    reach_bridge: Any
    health: dict[str, Any]
    readiness: dict[str, Any] | None = None
    _detached: bool = False

    @property
    def device_id(self) -> str:
        return self.bridge.device_id

    def detach(self) -> None:
        if self._detached:
            return
        self._detached = True
        try:
            unregister = getattr(self.computers, "unregister_guest_bridge", None)
            if callable(unregister):
                try:
                    unregister(self.bridge.device_id, expected=self.bridge)
                except TypeError:
                    unregister(self.bridge.device_id)
        finally:
            close = getattr(self.reach_bridge, "close", None)
            if callable(close):
                close()

    def __enter__(self) -> GuestReachAttachment:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.detach()


_GUEST_QGA_TRANSFER_SCRIPT = f"""
import base64, ctypes, errno, hashlib, json, os, platform, stat, sys
from pathlib import PurePosixPath

MAX_BYTES = {MAX_FILE_BYTES}
RESOLVE = 0x01 | 0x02 | 0x04 | 0x08  # NO_XDEV | NO_MAGICLINKS | NO_SYMLINKS | BENEATH

class OpenHow(ctypes.Structure):
    _fields_ = [("flags", ctypes.c_uint64), ("mode", ctypes.c_uint64), ("resolve", ctypes.c_uint64)]

def _openat2(parent_fd, rel, flags):
    if platform.system() != "Linux" or platform.machine() not in ("aarch64", "arm64", "x86_64"):
        raise RuntimeError("openat2 requires Linux arm64/x86_64")
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    how = OpenHow(flags=flags, mode=0, resolve=RESOLVE)
    fd = libc.syscall(ctypes.c_long(437), ctypes.c_int(parent_fd), ctypes.c_char_p(os.fsencode(rel)), ctypes.byref(how), ctypes.sizeof(how))
    if fd < 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return fd

def _linkat_empty(fd, parent_fd, name):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.linkat.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
    libc.linkat.restype = ctypes.c_int
    if libc.linkat(fd, b"", parent_fd, os.fsencode(name), 0x1000):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))

def _split_workspace(path):
    value = PurePosixPath(path)
    if not value.is_absolute() or len(value.parts) < 3 or value.parts[1] != "workspace" or ".." in value.parts or "\\x00" in path or len(os.fsencode(path)) > 1024:
        raise ValueError("path must be a normalized file beneath /workspace/")
    return list(value.parts[2:-1]), value.parts[-1]

def main():
    line = sys.stdin.buffer.readline(8193)
    if len(line) > 8192 or not line.endswith(b"\\n"):
        raise ValueError("missing bounded header")
    header = json.loads(line)
    direction = header["direction"]
    dir_parts, name = _split_workspace(header["path"])
    content = sys.stdin.buffer.read(MAX_BYTES + 1)
    if len(content) > MAX_BYTES:
        raise ValueError("payload exceeds 4MiB")
    root = os.open("/workspace", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    cur = root
    fd = None
    try:
        if direction == "upload":
            if header.get("bytes") != len(content) or header.get("sha256") != hashlib.sha256(content).hexdigest():
                raise ValueError("upload size/sha256 mismatch")
            for seg in dir_parts:
                try:
                    os.mkdir(seg, 0o755, dir_fd=cur)
                except FileExistsError:
                    pass
                nxt = _openat2(cur, seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
                if cur != root:
                    os.close(cur)
                cur = nxt
            anonymous = getattr(os, "O_TMPFILE", None)
            if anonymous is None:
                raise RuntimeError("O_TMPFILE unavailable")
            fd = os.open(".", anonymous | os.O_RDWR | os.O_CLOEXEC, 0o644, dir_fd=cur)
            view = memoryview(content)
            while view:
                written = os.write(fd, view)
                if not written:
                    raise OSError(errno.EIO, "short write")
                view = view[written:]
            os.fchmod(fd, 0o644)
            os.fsync(fd)
            _linkat_empty(fd, cur, name)
            os.fsync(cur)
            print(json.dumps({{"direction": "upload", "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}}))
        elif direction == "export":
            if content:
                raise ValueError("export does not accept payload")
            rel = "/".join(dir_parts + [name])
            fd = _openat2(root, rel, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("export target must be a regular file")
            if info.st_size > MAX_BYTES:
                raise ValueError("export target exceeds 4MiB")
            chunks = []
            total = 0
            while True:
                block = os.read(fd, min(32768, MAX_BYTES + 1 - total))
                if not block:
                    break
                chunks.append(block)
                total += len(block)
                if total > MAX_BYTES:
                    raise ValueError("export target grew beyond 4MiB")
            data = b"".join(chunks)
            print(json.dumps({{"direction": "export", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "data": base64.b64encode(data).decode("ascii")}}))
        else:
            raise ValueError("unsupported direction")
    finally:
        if fd is not None:
            os.close(fd)
        if cur != root:
            os.close(cur)
        os.close(root)

try:
    main()
except Exception as exc:
    print(json.dumps({{"error": type(exc).__name__, "message": str(exc)}}), file=sys.stderr)
    sys.exit(1)
""".strip()


def _read_bounded_host_source(source: Path | str | bytes | bytearray | None) -> bytes:
    if isinstance(source, (bytes, bytearray)):
        if len(source) > MAX_FILE_BYTES:
            raise ValueError(f"Upload payload exceeded {MAX_FILE_BYTES} bytes.")
        return bytes(source)
    if source is None:
        raise ValueError("Upload requires a regular host source file.")
    source_path = Path(source)
    if os.name == "nt":
        try:
            pre_info = source_path.lstat()
        except OSError as exc:
            raise ValueError(f"Upload source {str(source)!r} could not be opened safely: {exc}") from exc
        if stat.S_ISLNK(pre_info.st_mode):
            raise ValueError(f"Upload source {str(source)!r} could not be opened safely: symbolic link rejected.")
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    o_nonblock = getattr(os, "O_NONBLOCK", 0)
    o_binary = getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(source_path, os.O_RDONLY | nofollow | o_nonblock | o_binary)
    except OSError as exc:
        raise ValueError(f"Upload source {str(source)!r} could not be opened safely: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
            raise ValueError(f"Upload source {str(source)!r} is not a bounded regular file.")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            content = handle.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES or len(content) != info.st_size:
            raise ValueError(f"Upload source {str(source)!r} changed size or exceeded {MAX_FILE_BYTES} bytes.")
        return content
    finally:
        os.close(fd)


def _decode_qga_transfer_response(
    result: Any,
    *,
    direction: str,
    normalized_guest: str,
    expected_bytes: int,
    expected_sha: str,
) -> dict[str, Any]:
    exit_code = getattr(result, "exit_code", None)
    stdout = getattr(result, "stdout", "")
    stderr = getattr(result, "stderr", "")
    if exit_code != 0:
        detail = str(stderr or stdout).strip()[-512:]
        raise ValueError(f"Guest QGA {direction} failed for {normalized_guest!r} (exit={exit_code}): {detail}")
    try:
        parsed = json.loads(stdout)
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"Guest QGA {direction} returned invalid JSON for {normalized_guest!r}.") from exc
    if not isinstance(parsed, dict) or parsed.get("direction") != direction:
        raise ValueError(f"Guest QGA {direction} returned an unexpected envelope for {normalized_guest!r}.")
    reported_bytes = parsed.get("bytes")
    reported_sha = parsed.get("sha256")
    if type(reported_bytes) is not int or not (0 <= reported_bytes <= MAX_FILE_BYTES) or not isinstance(reported_sha, str):
        raise ValueError(f"Guest QGA {direction} returned invalid size/checksum metadata for {normalized_guest!r}.")
    if direction == "upload":
        if reported_bytes != expected_bytes or reported_sha != expected_sha:
            raise ValueError(f"Guest QGA upload checksum/size mismatch for {normalized_guest!r}.")
        return {
            "direction": "upload",
            "guestPath": normalized_guest,
            "bytes": expected_bytes,
            "sha256": expected_sha,
        }
    encoded = parsed.get("data")
    max_b64_len = ((MAX_FILE_BYTES + 2) // 3) * 4
    if not isinstance(encoded, str) or len(encoded) > max_b64_len:
        raise ValueError(f"Guest QGA export payload exceeded size bound for {normalized_guest!r}.")
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError(f"Guest QGA export returned invalid base64 for {normalized_guest!r}.") from exc
    if len(data) > MAX_FILE_BYTES or len(data) != reported_bytes or hashlib.sha256(data).hexdigest() != reported_sha:
        raise ValueError(f"Guest QGA export failed size/SHA-256 verification for {normalized_guest!r}.")
    return {"data": data, "sha256": reported_sha}


def make_engine_qga_transfer_fn(
    engine: Any,
    instance_id: str,
    *,
    timeout: float = 60.0,
) -> Callable[[str, str, Path | str | bytes | bytearray | None], dict[str, Any]]:
    """Build a bounded, openat2-anchored QGA upload/export transfer function over ``engine.execute``."""
    if not callable(getattr(engine, "execute", None)):
        raise ValueError("engine must expose a callable execute(instance_id, argv, timeout, input_data=...) method.")
    if not isinstance(instance_id, str) or not instance_id.strip():
        raise ValueError("instance_id must be a non-empty string.")
    validated_timeout = _validate_positive_finite(timeout, "timeout")

    def _transfer(direction: str, guest_path: str, source: Path | str | bytes | bytearray | None = None) -> dict[str, Any]:
        if direction not in ("upload", "export"):
            raise ValueError(f"Unsupported transfer direction: {direction!r}")
        normalized_guest, _rel = validate_guest_export_path(guest_path)
        content = _read_bounded_host_source(source) if direction == "upload" else b""
        expected_sha = hashlib.sha256(content).hexdigest()
        header = {
            "direction": direction,
            "path": normalized_guest,
            "bytes": len(content),
            "sha256": expected_sha,
        }
        payload = json.dumps(header, separators=(",", ":")).encode("utf-8") + b"\n" + content
        result = engine.execute(
            instance_id,
            ["/usr/bin/python3", "-B", "-I", "-c", _GUEST_QGA_TRANSFER_SCRIPT],
            validated_timeout,
            input_data=payload,
        )
        return _decode_qga_transfer_response(
            result,
            direction=direction,
            normalized_guest=normalized_guest,
            expected_bytes=len(content),
            expected_sha=expected_sha,
        )

    return _transfer


def attach_sandbox_guest_reach(
    computers: Any,
    *,
    engine: Any,
    instance_id: str,
    owner: str,
    state_root: Path | str | None = None,
    generation: int | None = None,
    device_id: str | None = None,
    target_port: int = DEFAULT_TARGET_PORT,
    access_mode: str = "browser-only",
    disposable: bool = True,
    network_policy: str = "internet-only",
    name: str = "Amplifier's own computer",
    spec: Any = None,
    accelerator: str | None = None,
    vm_isolated: bool | None = None,
    session_id: str | None = None,
    connect_timeout: float = 5.0,
    health_timeout: float = 30.0,
    connection_timeout: float = 15.0,
    readiness_timeout: float = 10.0,
    probe_browser: bool = True,
    state_dir: str | None = None,
    transfer_fn: Callable[..., Any] | None = None,
) -> GuestReachAttachment:
    """Open a Sandbox ``ReachBridge``, verify guest ``/health``, token, and browser readiness, and register on ``Computers``."""
    from sandbox_computer.engines.reach_bridge import (
        open_reach_bridge,
        read_guest_reach_connection,
        wait_for_reach_health,
    )

    resolved_vm_isolated = derive_vm_isolated(
        accelerator=accelerator,
        spec=spec,
        vm_isolated=vm_isolated,
    )
    reach_bridge = open_reach_bridge(engine, instance_id, connect_timeout=connect_timeout)
    try:
        start = getattr(reach_bridge, "start", None)
        if callable(start):
            start()
        health = wait_for_reach_health(
            reach_bridge.local_socket,
            target_port=target_port,
            timeout=health_timeout,
        )
        read_kwargs: dict[str, Any] = {"timeout": connection_timeout}
        if state_dir is not None:
            read_kwargs["state_dir"] = state_dir
        connection = read_guest_reach_connection(engine, instance_id, **read_kwargs)
        effective_transfer_fn = transfer_fn
        if effective_transfer_fn is None and callable(getattr(engine, "execute", None)):
            effective_transfer_fn = make_engine_qga_transfer_fn(engine, instance_id)
        guest_bridge = GuestReachBridge(
            device_id=device_id or f"sandbox-vm-{instance_id}",
            socket_path=reach_bridge.local_socket,
            token=connection["token"],
            target_port=target_port,
            instance_id=instance_id,
            owner=owner,
            state_root=state_root,
            generation=generation,
            access_mode=access_mode,
            browser_ready=False,
            vm_isolated=resolved_vm_isolated,
            session_id=session_id,
            disposable=disposable,
            network_policy=network_policy,
            name=name,
            transfer_fn=effective_transfer_fn,
            close_fn=reach_bridge.close,
        )
        readiness: dict[str, Any] | None = None
        if probe_browser:
            readiness = guest_bridge.probe_readiness_sync(timeout=readiness_timeout)
        computers.register_guest_bridge(guest_bridge)
    except BaseException:
        with suppress(Exception):
            reach_bridge.close()
        raise
    return GuestReachAttachment(
        computers=computers,
        bridge=guest_bridge,
        reach_bridge=reach_bridge,
        health=health,
        readiness=readiness,
    )


# ---------------------------------------------------------------------------
# EE3 Bounded Workspace Staging & Guest Artifact Export
# ---------------------------------------------------------------------------


def _assert_not_secret_stage_path(parts: Sequence[str], original: str) -> None:
    lowered = [part.lower() for part in parts]
    for seg in lowered:
        if seg in _FORBIDDEN_STAGE_SEGMENTS:
            raise ValueError(f"Staging path {original!r} is forbidden (sensitive directory {seg!r}).")
        if any(sub in seg for sub in _FORBIDDEN_STAGE_SUBSTRINGS):
            raise ValueError(f"Staging path {original!r} is forbidden (secret-named segment {seg!r}).")
    for idx in range(len(lowered) - 1):
        if lowered[idx] == ".docker" and lowered[idx + 1] == "config.json":
            raise ValueError(f"Staging path {original!r} is forbidden (Docker credentials).")
    name = lowered[-1]
    if (
        name in _FORBIDDEN_STAGE_FILENAMES
        or any(name.startswith(prefix) for prefix in _FORBIDDEN_STAGE_PREFIXES)
        or any(name.endswith(suffix) for suffix in _FORBIDDEN_STAGE_SUFFIXES)
    ):
        raise ValueError(f"Staging path {original!r} is forbidden (credential or secret file).")


def validate_relative_stage_path(relative_path: str) -> str:
    """Validate and normalize one workspace-relative staging path under EE3."""
    if not isinstance(relative_path, str) or not relative_path:
        raise ValueError("Staged file path must be a non-empty relative path string.")
    if (
        "\x00" in relative_path
        or "\\" in relative_path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in relative_path)
    ):
        raise ValueError(f"Staged file path {relative_path!r} contains forbidden characters.")
    if relative_path.startswith("/") or relative_path.endswith("/") or "//" in relative_path:
        raise ValueError(f"Staged file path {relative_path!r} must be a normalized relative file path.")
    if len(os.fsencode(relative_path)) > 512:
        raise ValueError(f"Staged file path {relative_path!r} exceeds maximum path length.")
    parts = relative_path.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Staged file path {relative_path!r} must not contain empty or dot segments.")
    if ":" in parts[0]:
        raise ValueError(f"Staged file path {relative_path!r} must not contain a drive prefix.")
    _assert_not_secret_stage_path(parts, relative_path)
    return "/".join(parts)


def validate_guest_export_path(guest_path: str) -> tuple[str, str]:
    """Validate a guest path strictly beneath ``/workspace/`` and return ``(guest_path, relative_path)``."""
    if not isinstance(guest_path, str) or not guest_path:
        raise ValueError("Guest export path must be a non-empty string.")
    if (
        "\x00" in guest_path
        or "\\" in guest_path
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in guest_path)
    ):
        raise ValueError(f"Guest export path {guest_path!r} contains forbidden characters.")
    if len(os.fsencode(guest_path)) > 1024:
        raise ValueError(f"Guest export path {guest_path!r} exceeds maximum path length.")
    if not guest_path.startswith("/workspace/") or guest_path.endswith("/") or "//" in guest_path:
        raise ValueError(f"Guest export path {guest_path!r} must be a normalized file under /workspace/.")
    rel = guest_path[len("/workspace/"):]
    parts = rel.split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Guest export path {guest_path!r} must not contain empty or dot segments.")
    if ":" in parts[0]:
        raise ValueError(f"Guest export path {guest_path!r} must not contain a drive prefix.")
    normalized_rel = "/".join(parts)
    return f"/workspace/{normalized_rel}", normalized_rel


def _open_regular_nofollow_under(root: Path, rel_parts: Sequence[str]) -> tuple[Path, bytes, tuple[int, int]]:
    """Open ``root / rel_parts`` without following any symlink at any path component."""
    if os.name != "nt" and os.open in getattr(os, "supports_dir_fd", ()):
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        o_directory = getattr(os, "O_DIRECTORY", 0)
        o_nonblock = getattr(os, "O_NONBLOCK", 0)
        dir_fd = os.open(root, os.O_RDONLY | o_directory)
        try:
            for segment in rel_parts[:-1]:
                next_fd = os.open(segment, os.O_RDONLY | o_directory | nofollow, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            file_fd = os.open(rel_parts[-1], os.O_RDONLY | nofollow | o_nonblock, dir_fd=dir_fd)
            try:
                info = os.fstat(file_fd)
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError(f"Staged path {'/'.join(rel_parts)!r} must be a regular file.")
                if info.st_size > MAX_FILE_BYTES:
                    raise ValueError(
                        f"Staged file {'/'.join(rel_parts)!r} exceeds maximum size of {MAX_FILE_BYTES} bytes."
                    )
                with os.fdopen(file_fd, "rb", closefd=False) as handle:
                    data = handle.read(MAX_FILE_BYTES + 1)
                if len(data) > MAX_FILE_BYTES or len(data) != info.st_size:
                    raise ValueError(
                        f"Staged file {'/'.join(rel_parts)!r} changed size or exceeded {MAX_FILE_BYTES} bytes."
                    )
                host_path = root.joinpath(*rel_parts)
                return host_path, data, (info.st_dev, info.st_ino)
            finally:
                os.close(file_fd)
        finally:
            os.close(dir_fd)

    # Portable fallback (Windows): verify every path segment is a non-symlink before opening.
    current = root
    for segment in rel_parts[:-1]:
        current = current / segment
        seg_info = current.lstat()
        if stat.S_ISLNK(seg_info.st_mode) or not stat.S_ISDIR(seg_info.st_mode):
            raise ValueError(f"Staged path {'/'.join(rel_parts)!r} traverses a non-directory or symbolic link.")
    host_path = current / rel_parts[-1]
    leaf_info = host_path.lstat()
    if stat.S_ISLNK(leaf_info.st_mode):
        raise ValueError(f"Staged path {'/'.join(rel_parts)!r} must not be a symbolic link.")
    o_binary = getattr(os, "O_BINARY", 0)
    file_fd = os.open(host_path, os.O_RDONLY | o_binary)
    try:
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Staged path {'/'.join(rel_parts)!r} must be a regular file.")
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError(
                f"Staged file {'/'.join(rel_parts)!r} exceeds maximum size of {MAX_FILE_BYTES} bytes."
            )
        with os.fdopen(file_fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES or len(data) != info.st_size:
            raise ValueError(
                f"Staged file {'/'.join(rel_parts)!r} changed size or exceeded {MAX_FILE_BYTES} bytes."
            )
        return host_path, data, (info.st_dev, info.st_ino)
    finally:
        os.close(file_fd)


@dataclass(frozen=True)
class StagedFilePlan:
    """Pre-verified host file entry ready to upload into ``/workspace/<stage_id>/``."""

    relative_path: str
    host_path: Path
    guest_path: str
    size_bytes: int
    sha256: str
    dev_ino: tuple[int, int]


@dataclass(frozen=True)
class WorkspaceStagingPlan:
    """Validated batch of regular workspace files under EE3 size and secret bounds."""

    stage_id: str
    guest_root: str
    workspace_root: Path
    files: tuple[StagedFilePlan, ...]
    total_bytes: int


def _resolve_upload_callable(
    *,
    transfer_fn: Callable[[Path, str], Any] | None,
    instance_id: str | None,
    owner: str | None,
    state_root: Path | str | None,
    generation: int | None,
) -> Callable[[Path, str], Any]:
    if transfer_fn is not None:
        return transfer_fn
    if not instance_id or not owner:
        raise ValueError("Staging requires either transfer_fn or Sandbox instance_id and owner.")
    from sandbox_computer import lib as sandbox_lib

    resolved_state_root = Path(state_root) if state_root is not None else None
    return lambda host_file, guest_path: sandbox_lib.transfer(
        instance_id,
        "upload",
        guest_path,
        owner,
        source=host_file,
        state_root=resolved_state_root,
        generation=generation,
    )


def plan_workspace_staging(
    workspace_root: Path | str,
    relative_paths: Sequence[str],
    *,
    stage_id: str | None = None,
) -> WorkspaceStagingPlan:
    """Validate all paths, symlinks, secret rules, and aggregate byte caps BEFORE uploading any file."""
    resolved_stage_id = stage_id if stage_id is not None else f"stage-{uuid.uuid4().hex[:16]}"
    if not isinstance(resolved_stage_id, str) or not _STAGE_ID_RE.fullmatch(resolved_stage_id):
        raise ValueError(f"Invalid stage_id: {resolved_stage_id!r}")
    if isinstance(relative_paths, (str, bytes)) or not isinstance(relative_paths, Sequence):
        raise ValueError("relative_paths must be a sequence of relative file path strings.")
    if not (1 <= len(relative_paths) <= MAX_STAGED_FILES):
        raise ValueError(f"stageFiles must contain between 1 and {MAX_STAGED_FILES} relative paths.")

    normalized_paths: list[str] = []
    seen: set[str] = set()
    for raw in relative_paths:
        norm = validate_relative_stage_path(raw)
        if norm in seen:
            raise ValueError(f"Duplicate staged file path: {norm!r}")
        seen.add(norm)
        normalized_paths.append(norm)

    try:
        root = Path(workspace_root).resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Workspace root is unavailable: {exc}") from exc
    if not root.is_dir():
        raise ValueError("Workspace root must be a directory.")

    guest_root = f"/workspace/{resolved_stage_id}"
    planned: list[StagedFilePlan] = []
    total_bytes = 0
    for rel in normalized_paths:
        parts = rel.split("/")
        try:
            host_file, data, dev_ino = _open_regular_nofollow_under(root, parts)
        except OSError as exc:
            raise ValueError(f"Cannot stage {rel!r} safely from workspace: {exc}") from exc
        total_bytes += len(data)
        if total_bytes > MAX_STAGE_TOTAL_BYTES:
            raise ValueError(
                f"Total staged file size ({total_bytes} bytes) exceeds maximum of {MAX_STAGE_TOTAL_BYTES} bytes."
            )
        planned.append(
            StagedFilePlan(
                relative_path=rel,
                host_path=host_file,
                guest_path=f"{guest_root}/{rel}",
                size_bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
                dev_ino=dev_ino,
            )
        )

    return WorkspaceStagingPlan(
        stage_id=resolved_stage_id,
        guest_root=guest_root,
        workspace_root=root,
        files=tuple(planned),
        total_bytes=total_bytes,
    )


def _verify_upload_integrity(
    plan_item: StagedFilePlan,
    upload_result: Any,
    *,
    workspace_root: Path | None,
) -> None:
    """Fail closed if the uploader's receipt or post-upload file state disagrees with the pre-read SHA-256."""
    has_receipt_sha = False
    if isinstance(upload_result, Mapping):
        if "bytes" in upload_result:
            reported_bytes = upload_result["bytes"]
            if type(reported_bytes) is not int or reported_bytes != plan_item.size_bytes:
                raise ValueError(
                    f"Staged file {plan_item.relative_path!r} byte-size mismatch after upload."
                )
        if "sha256" in upload_result:
            reported_sha = upload_result["sha256"]
            if not isinstance(reported_sha, str) or reported_sha.lower() != plan_item.sha256:
                raise ValueError(
                    f"Staged file {plan_item.relative_path!r} SHA-256 mismatch after upload."
                )
            has_receipt_sha = True
    if not has_receipt_sha and workspace_root is not None:
        try:
            _, post_data, post_dev_ino = _open_regular_nofollow_under(
                workspace_root, plan_item.relative_path.split("/")
            )
        except OSError as exc:
            raise ValueError(
                f"Staged file {plan_item.relative_path!r} could not be re-verified after upload: {exc}"
            ) from exc
        if post_dev_ino != plan_item.dev_ino or hashlib.sha256(post_data).hexdigest() != plan_item.sha256:
            raise ValueError(f"Staged file {plan_item.relative_path!r} changed during upload.")


def stage_single_workspace_file(
    plan_item: StagedFilePlan,
    *,
    workspace_root: Path | None = None,
    transfer_fn: Callable[[Path, str], Any] | None = None,
    instance_id: str | None = None,
    owner: str | None = None,
    state_root: Path | str | None = None,
    generation: int | None = None,
) -> dict[str, Any]:
    """Upload one pre-verified workspace file and enforce TOCTOU identity and SHA-256 integrity."""
    uploader = _resolve_upload_callable(
        transfer_fn=transfer_fn,
        instance_id=instance_id,
        owner=owner,
        state_root=state_root,
        generation=generation,
    )
    try:
        current_stat = plan_item.host_path.lstat()
    except OSError as exc:
        raise ValueError(f"Staged file {plan_item.relative_path!r} disappeared before upload: {exc}") from exc
    if (
        stat.S_ISLNK(current_stat.st_mode)
        or not stat.S_ISREG(current_stat.st_mode)
        or (current_stat.st_dev, current_stat.st_ino) != plan_item.dev_ino
    ):
        raise ValueError(f"Staged file {plan_item.relative_path!r} changed before upload.")

    upload_result = uploader(plan_item.host_path, plan_item.guest_path)
    _verify_upload_integrity(plan_item, upload_result, workspace_root=workspace_root)
    return {
        "relativePath": plan_item.relative_path,
        "guestPath": plan_item.guest_path,
        "bytes": plan_item.size_bytes,
        "sha256": plan_item.sha256,
    }


def stage_workspace_files(
    workspace_root: Path | str,
    relative_paths: Sequence[str],
    *,
    stage_id: str | None = None,
    transfer_fn: Callable[[Path, str], Any] | None = None,
    instance_id: str | None = None,
    owner: str | None = None,
    state_root: Path | str | None = None,
    generation: int | None = None,
) -> dict[str, Any]:
    """Validate and upload bounded regular workspace files into ``/workspace/<stage_id>/``."""
    plan = plan_workspace_staging(workspace_root, relative_paths, stage_id=stage_id)
    uploader = _resolve_upload_callable(
        transfer_fn=transfer_fn,
        instance_id=instance_id,
        owner=owner,
        state_root=state_root,
        generation=generation,
    )
    staged_files = [
        stage_single_workspace_file(item, workspace_root=plan.workspace_root, transfer_fn=uploader)
        for item in plan.files
    ]
    return {
        "stageId": plan.stage_id,
        "guestRoot": plan.guest_root,
        "files": staged_files,
        "totalBytes": plan.total_bytes,
    }


def _read_exported_bytes(raw_result: Any, guest_path: str) -> tuple[bytes, str | None]:
    """Decode raw bytes (and optional expected SHA-256) from a transfer_fn or sandbox_computer.lib.transfer result."""
    if isinstance(raw_result, (bytes, bytearray)):
        return bytes(raw_result), None
    if isinstance(raw_result, Mapping):
        expected_sha = raw_result.get("sha256")
        if expected_sha is not None and not isinstance(expected_sha, str):
            raise ValueError(f"Export result for {guest_path!r} had an invalid sha256 field.")
        if isinstance(raw_result.get("data"), (bytes, bytearray)):
            return bytes(raw_result["data"]), expected_sha
        artifact = raw_result.get("artifact")
        if isinstance(artifact, (str, Path)) and str(artifact):
            artifact_path = Path(artifact)
            if os.name == "nt":
                pre_info = artifact_path.lstat()
                if stat.S_ISLNK(pre_info.st_mode):
                    raise ValueError(f"Exported artifact for {guest_path!r} must not be a symbolic link.")
            nofollow = getattr(os, "O_NOFOLLOW", 0)
            o_binary = getattr(os, "O_BINARY", 0)
            fd = os.open(artifact_path, os.O_RDONLY | nofollow | o_binary)
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                    raise ValueError(f"Exported artifact for {guest_path!r} is not a bounded regular file.")
                with os.fdopen(fd, "rb", closefd=False) as handle:
                    data = handle.read(MAX_FILE_BYTES + 1)
                if len(data) > MAX_FILE_BYTES or len(data) != info.st_size:
                    raise ValueError(f"Exported artifact for {guest_path!r} exceeded {MAX_FILE_BYTES} bytes.")
                return data, expected_sha
            finally:
                os.close(fd)
    raise ValueError(f"Unsupported export transfer result for {guest_path!r}.")


def _ensure_private_export_root(export_root: Path) -> Path:
    if export_root.is_symlink():
        raise ValueError("export_root must not be a symbolic link.")
    if export_root.exists():
        info = export_root.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("export_root must be a non-symlink directory.")
        return export_root
    export_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with suppress(OSError):
        export_root.chmod(0o700)
    info = export_root.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError("export_root must be a non-symlink directory.")
    return export_root


def _write_exclusive_nofollow(export_root: Path, rel_parts: Sequence[str], data: bytes) -> Path:
    """Create subdirectories safely (no symlinks) and write ``data`` atomically with O_EXCL|O_NOFOLLOW mode 0600."""
    if os.name != "nt" and os.open in getattr(os, "supports_dir_fd", ()):
        nofollow = getattr(os, "O_NOFOLLOW", 0)
        o_directory = getattr(os, "O_DIRECTORY", 0)
        dir_fd = os.open(export_root, os.O_RDONLY | o_directory | nofollow)
        try:
            for segment in rel_parts[:-1]:
                try:
                    os.mkdir(segment, 0o700, dir_fd=dir_fd)
                except FileExistsError:
                    pass
                next_fd = os.open(segment, os.O_RDONLY | o_directory | nofollow, dir_fd=dir_fd)
                os.close(dir_fd)
                dir_fd = next_fd
            filename = rel_parts[-1]
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow
            file_fd = os.open(filename, flags, 0o600, dir_fd=dir_fd)
            try:
                if hasattr(os, "fchmod"):
                    os.fchmod(file_fd, 0o600)
                with os.fdopen(file_fd, "wb", closefd=False) as handle:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                with suppress(OSError):
                    os.unlink(filename, dir_fd=dir_fd)
                raise
            finally:
                os.close(file_fd)
        finally:
            os.close(dir_fd)
        return export_root.joinpath(*rel_parts)

    # Portable fallback (Windows): reject symlinks along every segment and open exclusively.
    current = export_root
    for segment in rel_parts[:-1]:
        current = current / segment
        if current.is_symlink():
            raise OSError(f"Refusing to traverse symbolic link {segment!r}.")
        if not current.exists():
            current.mkdir(mode=0o700)
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError(f"Export parent {segment!r} is not a regular directory.")
    target = current / rel_parts[-1]
    if target.is_symlink():
        raise OSError(f"Refusing to write to symbolic link {rel_parts[-1]!r}.")
    o_binary = getattr(os, "O_BINARY", 0)
    file_fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | o_binary, 0o600)
    try:
        with os.fdopen(file_fd, "wb", closefd=False) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        with suppress(OSError):
            target.unlink()
        raise
    finally:
        os.close(file_fd)
    return target


def _resolve_export_callable(
    *,
    transfer_fn: Callable[[str], Any] | None,
    instance_id: str | None,
    owner: str | None,
    state_root: Path | str | None,
    generation: int | None,
) -> Callable[[str], Any]:
    if transfer_fn is not None:
        return transfer_fn
    if not instance_id or not owner:
        raise ValueError("Export requires either transfer_fn or Sandbox instance_id and owner.")
    from sandbox_computer import lib as sandbox_lib

    resolved_state_root = Path(state_root) if state_root is not None else None
    return lambda guest_path: sandbox_lib.transfer(
        instance_id,
        "export",
        guest_path,
        owner,
        state_root=resolved_state_root,
        generation=generation,
    )


def plan_guest_artifact_exports(
    guest_paths: Sequence[str],
    export_root: Path | str,
) -> tuple[Path, tuple[tuple[str, str], ...]]:
    """Validate guest export paths and prepare the private host export root."""
    if isinstance(guest_paths, (str, bytes)) or not isinstance(guest_paths, Sequence):
        raise ValueError("guest_paths must be a sequence of /workspace/... guest path strings.")
    if not (1 <= len(guest_paths) <= MAX_EXPORT_FILES):
        raise ValueError(f"exportArtifacts must contain between 1 and {MAX_EXPORT_FILES} guest paths.")

    validated_paths: list[tuple[str, str]] = []
    seen_rel: set[str] = set()
    for raw in guest_paths:
        guest_path, rel = validate_guest_export_path(raw)
        if rel in seen_rel:
            raise ValueError(f"Duplicate guest export path: {guest_path!r}")
        seen_rel.add(rel)
        validated_paths.append((guest_path, rel))

    root = _ensure_private_export_root(Path(export_root))
    return root, tuple(validated_paths)


def export_single_guest_artifact(
    guest_path: str,
    export_root: Path | str,
    *,
    remaining_total_bytes: int = MAX_EXPORT_TOTAL_BYTES,
    transfer_fn: Callable[[str], Any] | None = None,
    instance_id: str | None = None,
    owner: str | None = None,
    state_root: Path | str | None = None,
    generation: int | None = None,
) -> dict[str, Any]:
    """Export one bounded guest file from ``/workspace/`` atomically into a private host directory."""
    normalized_guest, rel = validate_guest_export_path(guest_path)
    if type(remaining_total_bytes) is not int or remaining_total_bytes < 0:
        raise ValueError("remaining_total_bytes must be a non-negative integer.")
    root = _ensure_private_export_root(Path(export_root))
    exporter = _resolve_export_callable(
        transfer_fn=transfer_fn,
        instance_id=instance_id,
        owner=owner,
        state_root=state_root,
        generation=generation,
    )
    raw_result = exporter(normalized_guest)
    data, expected_sha = _read_exported_bytes(raw_result, normalized_guest)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError(
            f"Exported artifact {normalized_guest!r} ({len(data)} bytes) exceeds maximum of {MAX_FILE_BYTES} bytes."
        )
    if len(data) > remaining_total_bytes:
        raise ValueError(
            f"Total exported artifact size exceeds maximum of {MAX_EXPORT_TOTAL_BYTES} bytes."
        )
    actual_sha = hashlib.sha256(data).hexdigest()
    if expected_sha is not None and actual_sha != expected_sha:
        raise ValueError(f"Exported artifact {normalized_guest!r} failed SHA-256 verification.")
    rel_parts = rel.split("/")
    try:
        host_path = _write_exclusive_nofollow(root, rel_parts, data)
    except FileExistsError as exc:
        raise ValueError(
            f"Refusing to overwrite existing host export target {rel!r}."
        ) from exc
    except OSError as exc:
        raise ValueError(f"Cannot safely write exported artifact {rel!r}: {exc}") from exc
    return {
        "guestPath": normalized_guest,
        "relativePath": rel,
        "hostPath": str(host_path),
        "bytes": len(data),
        "sha256": actual_sha,
    }


def export_guest_artifacts(
    guest_paths: Sequence[str],
    export_root: Path | str,
    *,
    transfer_fn: Callable[[str], Any] | None = None,
    instance_id: str | None = None,
    owner: str | None = None,
    state_root: Path | str | None = None,
    generation: int | None = None,
) -> dict[str, Any]:
    """Export bounded guest files from ``/workspace/`` into a private non-overwriting host directory."""
    root, validated_paths = plan_guest_artifact_exports(guest_paths, export_root)
    exporter = _resolve_export_callable(
        transfer_fn=transfer_fn,
        instance_id=instance_id,
        owner=owner,
        state_root=state_root,
        generation=generation,
    )
    exported_files: list[dict[str, Any]] = []
    total_bytes = 0
    for guest_path, _rel in validated_paths:
        item = export_single_guest_artifact(
            guest_path,
            root,
            remaining_total_bytes=MAX_EXPORT_TOTAL_BYTES - total_bytes,
            transfer_fn=exporter,
        )
        total_bytes += int(item["bytes"])
        exported_files.append(item)
    return {
        "exportRoot": str(root),
        "files": exported_files,
        "totalBytes": total_bytes,
    }


_ACTIVE_EXPORT_LOCK = threading.Lock()
_ACTIVE_EXPORT_RUNS: dict[Path, dict[str, int]] = {}


def _active_export_base_key(export_base: Path | str) -> Path:
    return Path(export_base).resolve()


@contextmanager
def active_verification_export_run(
    export_base: Path | str,
    run_name: str,
    *,
    prune_on_final_release: bool = False,
    prune_fn: Callable[..., Any] | None = None,
) -> Iterator[None]:
    """Register ``run_name`` under ``export_base`` while active so concurrent pruning never evicts it.

    Reference-counted per ``(export_base, run_name)`` so an outer coroutine and worker threads
    can hold overlapping guards; ``run_name`` stays protected until the final holder exits.
    When ``prune_on_final_release`` is True, best-effort post-settlement pruning runs once the
    final holder releases ``run_name`` (never raising out of cleanup).
    """
    key = _active_export_base_key(export_base)
    name = str(run_name)
    with _ACTIVE_EXPORT_LOCK:
        counts = _ACTIVE_EXPORT_RUNS.setdefault(key, {})
        counts[name] = counts.get(name, 0) + 1
    try:
        yield
    finally:
        became_idle = False
        with _ACTIVE_EXPORT_LOCK:
            counts = _ACTIVE_EXPORT_RUNS.get(key)
            if counts is not None and name in counts:
                remaining = counts[name] - 1
                if remaining <= 0:
                    counts.pop(name, None)
                    became_idle = True
                    if not counts:
                        _ACTIVE_EXPORT_RUNS.pop(key, None)
                else:
                    counts[name] = remaining
        if became_idle and prune_on_final_release:
            pruner = prune_fn if callable(prune_fn) else prune_verification_exports
            with suppress(Exception):
                pruner(export_base, keep_names={name})


def _dir_regular_bytes_nofollow(directory: Path) -> int:
    """Sum regular-file byte sizes under ``directory`` without following any symbolic links."""
    total = 0
    for root, _dirs, files in os.walk(directory, topdown=True, followlinks=False):
        root_path = Path(root)
        for filename in files:
            try:
                info = (root_path / filename).lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def _remove_export_run_dir(export_base: Path, entry: Path) -> bool:
    """Remove a verified non-symlink run directory using race-safe ``shutil.rmtree``."""
    try:
        if export_base.is_symlink() or entry.is_symlink():
            return False
        info = entry.lstat()
    except FileNotFoundError:
        return True
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or not entry.is_dir():
        return False
    try:
        shutil.rmtree(entry)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _scan_export_runs(base: Path, keep: set[str]) -> list[tuple[float, str, Path, int, bool]]:
    runs: list[tuple[float, str, Path, int, bool]] = []
    with os.scandir(base) as entries:
        for entry in entries:
            if entry.is_symlink() or not _EXPORT_RUN_DIR_RE.fullmatch(entry.name):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
                continue
            entry_path = Path(entry.path)
            size_bytes = _dir_regular_bytes_nofollow(entry_path)
            runs.append((info.st_mtime, entry.name, entry_path, size_bytes, entry.name in keep))
    runs.sort(key=lambda item: (item[0], item[1]))
    return runs


def _select_evicted_runs(
    runs: list[tuple[float, str, Path, int, bool]],
    *,
    current_time: float,
    max_runs: int,
    max_age_seconds: float,
    max_total_bytes: int,
) -> tuple[list[tuple[float, str, Path, int, bool]], list[tuple[float, str, Path, int, bool]]]:
    evict: list[tuple[float, str, Path, int, bool]] = []
    remaining: list[tuple[float, str, Path, int, bool]] = []
    for run in runs:
        mtime, _name, _path, _size, is_kept = run
        if not is_kept and (current_time - mtime) > max_age_seconds:
            evict.append(run)
        else:
            remaining.append(run)

    while len(remaining) > max_runs:
        victim_idx = next((idx for idx, item in enumerate(remaining) if not item[4]), None)
        if victim_idx is None:
            break
        evict.append(remaining.pop(victim_idx))

    remaining_bytes = sum(item[3] for item in remaining)
    while remaining_bytes > max_total_bytes:
        victim_idx = next((idx for idx, item in enumerate(remaining) if not item[4]), None)
        if victim_idx is None:
            break
        victim = remaining.pop(victim_idx)
        remaining_bytes -= victim[3]
        evict.append(victim)

    return evict, remaining


def prune_verification_exports(
    export_base: Path | str,
    *,
    max_runs: int = 20,
    max_age_seconds: float = 24 * 3600,
    max_total_bytes: int = 128 * 1024 * 1024,
    keep_names: set[str] | frozenset[str] | None = None,
    now: float | None = None,
) -> dict[str, int]:
    """Prune old managed verification-export run directories safely without following symlinks."""
    if type(max_runs) is not int or max_runs < 0:
        raise ValueError("max_runs must be a non-negative integer.")
    if isinstance(max_age_seconds, bool) or not isinstance(max_age_seconds, (int, float)) or not math.isfinite(max_age_seconds) or max_age_seconds < 0:
        raise ValueError("max_age_seconds must be a non-negative finite number.")
    if type(max_total_bytes) is not int or max_total_bytes < 0:
        raise ValueError("max_total_bytes must be a non-negative integer.")
    current_time = time.time() if now is None else float(now)
    if isinstance(now, bool) or not math.isfinite(current_time):
        raise ValueError("now must be a finite timestamp.")

    base = Path(export_base)
    try:
        base_info = base.lstat()
    except OSError:
        return {"removed": 0, "removedBytes": 0, "kept": 0, "keptBytes": 0}
    if stat.S_ISLNK(base_info.st_mode) or not stat.S_ISDIR(base_info.st_mode):
        return {"removed": 0, "removedBytes": 0, "kept": 0, "keptBytes": 0}

    resolved_base = _active_export_base_key(base)
    keep = set(keep_names) if keep_names else set()
    with _ACTIVE_EXPORT_LOCK:
        keep.update(_ACTIVE_EXPORT_RUNS.get(resolved_base, ()))
    runs = _scan_export_runs(base, keep)
    to_evict, remaining = _select_evicted_runs(
        runs,
        current_time=current_time,
        max_runs=max_runs,
        max_age_seconds=float(max_age_seconds),
        max_total_bytes=max_total_bytes,
    )

    removed = 0
    removed_bytes = 0
    for run in to_evict:
        with _ACTIVE_EXPORT_LOCK:
            if run[1] in _ACTIVE_EXPORT_RUNS.get(resolved_base, ()):
                remaining.append(run)
                continue
        if _remove_export_run_dir(base, run[2]):
            removed += 1
            removed_bytes += run[3]
        else:
            remaining.append(run)

    return {
        "removed": removed,
        "removedBytes": removed_bytes,
        "kept": len(remaining),
        "keptBytes": sum(item[3] for item in remaining),
    }


def is_guest_workspace_file_url(url: str) -> bool:
    """Return True if ``url`` is a normalized ``file:///workspace/...`` URL with no traversal."""
    from urllib.parse import unquote

    parsed = urlsplit_safe(url)
    if parsed is None or parsed.scheme.lower() != "file":
        return False
    if parsed.netloc not in ("", "localhost"):
        return False
    raw_path = parsed.path
    decoded_path = unquote(raw_path)
    for candidate in (raw_path, decoded_path):
        if (
            not candidate.startswith("/workspace/")
            or "//" in candidate
            or "\x00" in candidate
            or "\\" in candidate
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate)
        ):
            return False
        parts = PurePosixPath(candidate).parts
        if len(parts) < 3 or parts[0] != "/" or parts[1] != "workspace":
            return False
        if any(seg in ("", ".", "..") for seg in candidate[len("/workspace/"):].split("/")):
            return False
    return True


def urlsplit_safe(url: str):
    from urllib.parse import urlsplit

    if not isinstance(url, str) or not url.strip():
        return None
    try:
        return urlsplit(url.strip())
    except ValueError:
        return None
