"""Explicit MCP authorization using the SDK's OAuth protocol implementation.

Only the existing private-file writer handles credentials. App state contains
connection progress, consent scopes and an authorization link, never tokens.
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import secrets
import time
from urllib.parse import parse_qs, urlsplit
import uuid

from .deployment import validate_origin, write_private
from .mcp_connection import AuthenticationRequired

CALLBACK_PATH = "/oauth/mcp/callback"


def client_configuration(value):
    """Validate public client identity; secrets remain environment references."""
    if not isinstance(value, dict) or set(value) - {
        "clientMetadataUrl", "issuer", "clientId", "clientSecretEnv"
    }:
        raise ValueError("Use a client metadata URL or an issuer and registered client ID.")
    if not value:
        return {}
    for key, field in value.items():
        if not isinstance(field, str) or not field or len(field) > 2000 or any(ord(c) < 33 for c in field):
            raise ValueError("OAuth client settings must be nonempty text without whitespace.")
    if "clientMetadataUrl" in value:
        parsed = urlsplit(value["clientMetadataUrl"])
        if len(value) != 1 or parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or parsed.query or parsed.path in {"", "/"}:
            raise ValueError("Use one credential-free HTTPS client metadata URL, without other client settings.")
    else:
        from .smart_tool_lifecycle import endpoint
        if not value.get("issuer") or not value.get("clientId"):
            raise ValueError("A registered OAuth client requires its exact issuer and client ID.")
        endpoint(value["issuer"])
        if "clientSecretEnv" in value and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value["clientSecretEnv"]):
            raise ValueError("Client secret must name an existing host environment variable, not a secret value.")
    return copy.deepcopy(value)


class Storage:
    """SDK TokenStorage; files are bound to the exact connection configuration."""
    def __init__(self, owner, identity):
        from .smart_tools import configuration_key
        self.owner, self.identity = owner, identity
        self.key = configuration_key(owner.manager._server(identity))
        self.path = owner.manager.root / "credentials" / (self.key + ".json")
        self.data = json.loads(self.path.read_text()) if self.path.exists() else {}

    def save(self):
        from .smart_tools import configuration_key
        if configuration_key(self.owner.manager._server(self.identity)) != self.key:
            raise ValueError("The connection changed during authorization.")
        encoded = json.dumps(self.data)
        if len(encoded.encode()) > 256_000:
            raise ValueError("The authorization server returned oversized credential metadata.")
        write_private(self.path, encoded)

    async def get_tokens(self):
        from mcp.shared.auth import OAuthToken
        data = copy.deepcopy(self.data.get("tokens"))
        if data is None:
            return None
        if self.data.get("expiresAt") is not None:
            data["expires_in"] = max(-1, int(self.data["expiresAt"] - time.time()))
        return OAuthToken.model_validate(data)

    async def set_tokens(self, tokens):
        self.data.update(tokens=tokens.model_dump(mode="json"), expiresAt=time.time() + tokens.expires_in if tokens.expires_in is not None else None)
        provider = getattr(self, "provider", None)
        if provider is not None:
            from amplifier_module_tool_mcp.oauth import snapshot_oauth_state
            snapshot = snapshot_oauth_state(provider)
            # Some SDK versions call storage before assigning their expiry.
            # This absolute acquired-at value remains the persistence owner.
            snapshot["expiresAt"] = self.data["expiresAt"]
            self.data.update(snapshot)
        self.save()
        await self.owner.manager._change(lambda _: self.owner.manager._server(self.identity).update(
            authorization={"consent":"granted", "grantedScopes":tokens.scope.split()[:50] if tokens.scope else None,
                           "requestedScopes": self.owner.sessions.get(self.identity, {}).get("public", {}).get("requestedScopes", []),
                           "source":"oauth-token-response"}))

    async def get_client_info(self):
        from mcp.shared.auth import OAuthClientInformationFull
        return OAuthClientInformationFull.model_validate(self.data["client"]) if self.data.get("client") else None

    async def set_client_info(self, info):
        self.data["client"] = info.model_dump(mode="json")
        self.save()


class Authorization:
    def __init__(self, manager):
        self.manager, self.sessions = manager, {}

    def status(self, identity):
        self.manager._server(identity)
        return {**copy.deepcopy(self.sessions.get(identity, {}).get("public", {"id":identity, "phase":"idle"})),
                "account": copy.deepcopy(self.manager._server(identity).get("account", {"status":"unknown"}))}

    def origin(self, value=None):
        config = getattr(self.manager.service, "server_config", {})
        port = config.get("port", getattr(self.manager.service, "port", 8941))
        allowed = set(config.get("public_origins", [])) | {f"{scheme}://{host}:{port}" for scheme in ("http", "https") for host in ("127.0.0.1", "localhost", "[::1]")}
        scheme = "https" if config.get("tls", {}).get("method", "none") != "none" else "http"
        selected = validate_origin(value or next(iter(config.get("public_origins", [])), f"{scheme}://127.0.0.1:{port}"))
        if selected not in {validate_origin(v) for v in allowed}:
            raise ValueError("Use this app's configured origin for the authorization callback.")
        if urlsplit(selected).scheme != "https" and urlsplit(selected).hostname not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("Remote authorization callbacks require HTTPS.")
        return selected

    async def provider(self, identity, interactive=False, origin=None):
        from amplifier_module_tool_mcp.oauth import ClientConfigurationRequired, create_oauth_provider
        from mcp.shared.auth import OAuthClientMetadata
        row = self.manager._server(identity)
        if row.get("transport") != "streamable-http" or row.get("auth") != "oauth":
            raise ValueError("Configure this connection for Streamable HTTP and OAuth first.")
        storage = Storage(self, identity)
        if not interactive and not storage.data.get("tokens"):
            await self.manager._change(lambda _: row.update(status="auth-required", connectionState="auth-required", error="Sign in explicitly to authorize this connection."))
            raise AuthenticationRequired("Sign in explicitly to authorize this connection.")
        redirect_uri = self.origin(origin) + CALLBACK_PATH if interactive else storage.data.get("redirectUri", self.origin() + CALLBACK_PATH)
        if interactive and storage.data.get("redirectUri") != redirect_uri:
            storage.data.pop("client", None)
        storage.data["redirectUri"] = redirect_uri
        configured = row.get("oauth", {})
        if not configured and not storage.data.get("client"):
            raise ClientConfigurationRequired(
                "Edit this connection's sign-in setup: enter a client metadata URL or the issuer and registered client ID supplied by your service. New automatic client registration is no longer used.")
        client_secret = None
        if variable := configured.get("clientSecretEnv"):
            client_secret = os.environ.get(variable)
            if not client_secret:
                raise ClientConfigurationRequired(f"Set the host environment variable {variable} before signing in.")
        metadata = OAuthClientMetadata(client_name="Amplifier",
            redirect_uris=[redirect_uri], token_endpoint_auth_method="client_secret_basic" if client_secret else "none",
            application_type="web")
        static_client = None
        if configured.get("clientId"):
            static_client = {**metadata.model_dump(mode="json"),
                "issuer": configured["issuer"], "client_id": configured["clientId"],
                **({"client_secret": client_secret} if client_secret else {})}

        async def redirect(url):
            if not interactive:
                raise AuthenticationRequired("Authorization expired or changed. Start sign-in explicitly.")
            parsed = urlsplit(url)
            # The SDK chooses/discovers the endpoint and verifies issuer/resource.
            # Host presentation additionally rejects unsafe schemes/credentials.
            if len(url) > 16_000 or parsed.username or parsed.password or parsed.fragment or any(c.isspace() for c in url) or (parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"})):
                raise ValueError("The authorization server supplied an unsafe browser URL.")
            query = parse_qs(parsed.query)
            state = query.get("state", [None])[0]
            if not state or query.get("redirect_uri") != [redirect_uri] or query.get("code_challenge_method") != ["S256"]:
                raise ValueError("The authorization redirect is not bound to this login.")
            session = self.sessions[identity]
            session["state"] = state
            session["origin"] = self.origin(origin)
            await self.publish(identity, phase="waiting", url=url, authorizationServer=f"{parsed.scheme}://{parsed.netloc}",
                               requestedScopes=query.get("scope", [""])[0].split()[:50])
            await self.manager._change(lambda _: row.update(status="auth-required", connectionState="auth-required"))

        async def callback():
            return await self.sessions[identity]["callback"]

        provider = create_oauth_provider(row["url"], metadata, storage,
            redirect_handler=redirect, callback_handler=callback,
            client_metadata_url=configured.get("clientMetadataUrl"), static_client=static_client,
            saved_state=storage.data)
        storage.provider = provider
        return provider

    async def publish(self, identity, **fields):
        session = self.sessions[identity]
        session["public"].update(fields, updatedAt=time.time())
        await self.manager._change(lambda _: self.manager._server(identity).update(login=copy.deepcopy(session["public"])))

    async def start(self, identity, origin=None):
        previous = self.sessions.get(identity)
        if previous and not previous["task"].done():
            return self.status(identity)
        self.origin(origin)
        session = {"callback":asyncio.get_running_loop().create_future(),
                   "public":{"id":identity, "loginId":uuid.uuid4().hex, "phase":"starting", "expiresAt":time.time()+600}}
        self.sessions[identity] = session

        async def run():
            from amplifier_module_tool_mcp.oauth import ClientConfigurationRequired
            try:
                provider = await self.provider(identity, interactive=True, origin=origin)
                await self.manager.connect(identity, reconnect=True, auth=provider, auth_timeout=600)
                await self.publish(identity, phase="ready", url=None)
            except asyncio.CancelledError:
                await self.publish(identity, phase="cancelled", url=None)
                raise
            except ClientConfigurationRequired as exc:
                await self.publish(identity, phase="error", url=None, error=str(exc))
            except Exception:
                # SDK exceptions may contain authorization response bodies.
                await self.publish(identity, phase="error", url=None,
                    error="Sign-in did not complete. Check the server's OAuth support or configure its documented credentials.")
            finally:
                session.pop("state", None)
                future = session["callback"]
                if not future.done():
                    future.cancel()
                elif not future.cancelled():
                    future.exception()
                session.pop("callback", None)
        session["task"] = asyncio.create_task(run())
        await self.publish(identity)
        return self.status(identity)

    async def callback(self, query, origin):
        from mcp.shared.auth import AuthorizationCodeResult
        if any(len(query.getall(k, [])) > 1 for k in ("state", "code", "iss", "error")):
            raise ValueError("The authorization callback is invalid.")
        state = query.get("state", "")
        if not isinstance(state, str) or not 1 <= len(state) <= 1000:
            raise ValueError("The authorization callback is invalid or expired.")
        session = next((s for s in self.sessions.values() if s.get("state") and secrets.compare_digest(s["state"], state)), None)
        if not session or session["callback"].done() or session["public"]["expiresAt"] < time.time() or session["origin"] != origin:
            raise ValueError("The authorization callback is invalid or expired.")
        session.pop("state", None)  # one callback, including provider denial
        if query.get("error"):
            session["callback"].set_exception(AuthenticationRequired("The user did not grant authorization."))
        else:
            code, issuer = query.get("code", ""), query.get("iss")
            if not 1 <= len(code) <= 8000 or issuer and len(issuer) > 2000:
                session["callback"].set_exception(ValueError("The authorization callback is invalid."))
                raise ValueError("The authorization callback is invalid.")
            session["callback"].set_result(AuthorizationCodeResult(code=code, state=state, iss=issuer))
        return "Authorization response received. Return to Amplifier to check the connection."

    async def cancel(self, identity):
        session = self.sessions.get(identity)
        if session and not session["task"].done():
            session["task"].cancel()
            await asyncio.gather(session["task"], return_exceptions=True)
        return self.status(identity)

    async def forget(self, identity):
        await self.cancel(identity)
        await self.manager.disconnect(identity)
        Storage(self, identity).path.unlink(missing_ok=True)
        self.sessions.pop(identity, None)
        row = self.manager._server(identity)
        await self.manager.accounts.changed(row, {"status": "unconfirmed" if row.get("accountBinding") else "unknown", **({"expected": copy.deepcopy(row["accountBinding"]), "detail": "Local sign-in was removed. The previously accepted account remains bound; sign in explicitly to confirm it."} if row.get("accountBinding") else {})})
        await self.manager._change(lambda _: row.update(authorization={"consent":"unknown", "requestedScopes":[], "grantedScopes":None}, login={"id":identity,"phase":"idle"}))
        return {"id":identity, "localCredentials":"removed", "remoteRevocation":"not-attempted"}

    def secret_values(self):
        result = set()
        for row in self.manager.state["servers"]:
            if row.get("auth") != "oauth":
                continue
            data = Storage(self, row["id"]).data
            for field in ("tokens", "client"):
                result.update(v for k, v in data.get(field, {}).items() if k in {"access_token", "refresh_token", "client_secret"} and isinstance(v, str) and v)
        return result

    async def close(self):
        await asyncio.gather(*(self.cancel(identity) for identity in list(self.sessions)), return_exceptions=True)


from aiohttp.web_log import AccessLogger, KeyMethod
import functools as _functools
import re as _re

_SETUP_PROXY_LOG_TOKEN_RE = _re.compile(r'(/api/setup-proxy-session/)[^/\s?]+')


class SafeAccessLogger(AccessLogger):
    _FORMAT_CACHE: dict[str, tuple[str, list[KeyMethod]]] = {}

    def __init__(self, logger, log_format: str = AccessLogger.LOG_FORMAT) -> None:
        # Bypass AccessLogger._FORMAT_CACHE so subclass formatters (e.g. _format_r)
        # are bound instead of the base class's unredacted AccessLogger._format_r.
        super(AccessLogger, self).__init__(logger, log_format=log_format)
        cache = type(self)._FORMAT_CACHE
        compiled = cache.get(log_format)
        if not compiled:
            compiled = self.compile_format(log_format)
            cache[log_format] = compiled
        self._log_format, self._methods = compiled

    def compile_format(self, log_format: str) -> tuple[str, list[KeyMethod]]:
        cls = type(self)
        methods: list[KeyMethod] = []
        for atom in self.FORMAT_RE.findall(log_format):
            if atom[1] == "":
                format_key1 = self.LOG_FORMAT_MAP[atom[0]]
                m = getattr(cls, "_format_%s" % atom[0])
                methods.append(KeyMethod(format_key1, m))
            else:
                format_key2 = (self.LOG_FORMAT_MAP[atom[2]], atom[1])
                m = getattr(cls, "_format_%s" % atom[2])
                methods.append(KeyMethod(format_key2, _functools.partial(m, atom[1])))
        log_format = self.FORMAT_RE.sub(r"%s", log_format)
        log_format = self.CLEANUP_RE.sub(r"%\1", log_format)
        return log_format, methods

    @staticmethod
    def _redact_path(path: str) -> str:
        return _SETUP_PROXY_LOG_TOKEN_RE.sub(r'\1[redacted]', path)

    @staticmethod
    def _format_r(request, response, elapsed):
        # OAuth callbacks carry one-time codes in the query, and setup-proxy routes carry
        # ephemeral bearer path tokens. Never write either to access logs.
        safe_path = SafeAccessLogger._redact_path(request.path)
        return f"{request.method} {safe_path} HTTP/{request.version.major}.{request.version.minor}"
