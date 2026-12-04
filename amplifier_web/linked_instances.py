"""Opt-in Amplifier installation links. Status is the only peer capability."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass

import aiohttp
from aiohttp import web
from filelock import FileLock, Timeout

from .deployment import validate_origin, write_private
from .errors import AppError

PREFIX = "/api/linked-instances/v1"
PEER_PREFIX = PREFIX + "/peer"
PEER_PATHS = frozenset({PEER_PREFIX + "/enroll", PEER_PREFIX + "/status"})
OFFER_PREFIX = "amp-link-v1."
OFFER_TTL = 300
MAX_BODY = 4096
MAX_STATE = 2 * 1024 * 1024
MAX_COMMANDS = 512
MAX_LINKS = 64
LOCAL_TLS = {"method": "ca", "cert": "config/tls/leaf.crt", "key": "config/tls/leaf.key"}
IDENTITY = r"[a-f0-9]{32}"
DIGEST = r"[a-f0-9]{64}"
SECRET = r"[A-Za-z0-9_-]{43}"
COMMAND = r"[A-Za-z0-9_.:-]{1,120}"

ERRORS = {
    "link_invalid": (400, "The link request is invalid."),
    "link_unsupported": (403, "This installation does not permit that link operation."),
    "link_not_found": (404, "No matching link was found."),
    "link_revoked": (403, "This link was revoked or is no longer authorized."),
    "link_offer_used": (409, "This offer was already used."),
    "link_offer_expired": (410, "This offer expired or is no longer valid."),
    "link_already_linked": (409, "These installations already have a link in this direction. Revoke the existing link on both installations before pairing again."),
    "link_ambiguous": (409, "More than one link is active in this direction. Revoke the extra links before checking availability."),
    "link_command_conflict": (409, "This command ID is already bound to a different request."),
    "link_verification_failed": (502, "The other Amplifier installation could not be verified."),
    "link_unavailable": (503, "The other Amplifier installation did not answer."),
    "link_join_unconfirmed": (503, "Joining was not confirmed. Reconcile with the same code and command ID."),
    "link_capacity": (409, "This installation reached its link or receipt limit."),
    "link_store_unavailable": (503, "The private link store is unavailable."),
}


def failure(code):
    status, message = ERRORS[code]
    return AppError(message, status, code=code)


def record(value, **fields):
    if not isinstance(value, dict) or value.keys() != fields.keys():
        return False
    return all(isinstance(value[key], str) and re.fullmatch(pattern, value[key])
               for key, pattern in fields.items())


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _digest(value):
    return hashlib.sha256(value).hexdigest()


def _origin(value):
    try:
        if (len(value) > 300 or not value.startswith("https://") or
                validate_origin(value) != value or any(ord(char) < 33 for char in value)):
            raise ValueError
    except (ValueError, TypeError):
        raise failure("link_invalid") from None
    return value


def _encode_offer(offer):
    return OFFER_PREFIX + base64.urlsafe_b64encode(_json(offer)).decode().rstrip("=")


def _parse_offer(code):
    if not isinstance(code, str) or not re.fullmatch(r"amp-link-v1\.[A-Za-z0-9_-]{1,1024}", code):
        raise failure("link_invalid")
    data = code[len(OFFER_PREFIX):]
    try:
        offer = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)))
    except (ValueError, RecursionError):
        raise failure("link_invalid") from None
    if (not record(offer, origin=r".{1,300}", instanceId=IDENTITY, fingerprint=DIGEST, secret=SECRET)
            or _encode_offer(offer) != code):
        raise failure("link_invalid")
    _origin(offer["origin"])
    return offer


@dataclass(frozen=True)
class DirectRoute:
    origin: str
    fingerprint: str


class _EnrollmentRefused(AppError):
    """A typed, pinned peer reply that settles this exact enrollment."""


class _EnrollmentPrecondition(AppError):
    """This attempt could not enroll, but that says nothing about a prior attempt."""


# The issuer checks the saved enrollment/refusal before testing the offer TTL.
# These replies apply to the exact enrollment payload, not another command.
_ENROLLMENT_REFUSALS = frozenset({
    "link_offer_used", "link_offer_expired", "link_revoked", "link_already_linked",
})
_ENROLLMENT_PRECONDITIONS = frozenset({"link_unsupported", "link_verification_failed"})


class DirectTransport:
    """Typed transport seam. Never forward generic URLs, methods or app actions."""

    async def enroll(self, route, payload):
        return await self._post(route, "enroll", payload)

    async def status(self, route, payload, credential):
        return await self._post(route, "status", payload, credential)

    @staticmethod
    async def _result(response, *, enrollment=False):
        statuses = {200, 403, 409, 410, 502} if enrollment else {200, 403, 409, 410}
        if response.status in statuses and response.content_type == "application/json":
            # Read to EOF even for a refusal. A valid JSON prefix doesn't make
            # an oversized or truncated response an authoritative refusal.
            data = bytearray()
            async for chunk in response.content.iter_chunked(MAX_BODY):
                data.extend(chunk)
                if len(data) > MAX_BODY:
                    raise failure("link_verification_failed")
            packet = json.loads(data)
            if response.status == 200 and isinstance(packet, dict) and set(packet) == {"result"}:
                return packet["result"]
            code = packet.get("code") if isinstance(packet, dict) else None
            if isinstance(code, str) and code in ERRORS and ERRORS[code][0] == response.status:
                if enrollment:
                    if (set(packet) == {"code", "error", "accepted"}
                            and packet["accepted"] is False and isinstance(packet["error"], str)):
                        if code in _ENROLLMENT_REFUSALS:
                            raise _EnrollmentRefused(ERRORS[code][1], response.status, code=code)
                        if code in _ENROLLMENT_PRECONDITIONS:
                            raise _EnrollmentPrecondition(ERRORS[code][1], response.status, code=code)
                elif code in _ENROLLMENT_REFUSALS | {"link_unsupported", "link_ambiguous"}:
                    raise failure(code)
        raise failure("link_verification_failed")

    async def _post(self, route, operation, payload, credential=None):
        try:
            headers = {"Authorization": "Bearer ali_" + credential} if credential is not None else {}
            # Fingerprint verification occurs on each new TLS connection before
            # aiohttp transmits HTTP headers or body. No ambient roots, cookies,
            # redirects, proxy environment, or shared connection pool.
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5),
                                             cookie_jar=aiohttp.DummyCookieJar(),
                                             trust_env=False, auto_decompress=False) as client:
                async with client.post(route.origin + PEER_PREFIX + "/" + operation,
                                       json=payload, headers=headers,
                                       ssl=aiohttp.Fingerprint(bytes.fromhex(route.fingerprint)),
                                       allow_redirects=False) as response:
                    return await self._result(response, enrollment=operation == "enroll")
        except (aiohttp.ServerFingerprintMismatch, aiohttp.ClientSSLError) as exc:
            if operation == "enroll":
                # These connector errors happen before the HTTP request is sent.
                status, message = ERRORS["link_verification_failed"]
                raise _EnrollmentPrecondition(message, status, code="link_verification_failed") from None
            if isinstance(exc, aiohttp.ServerFingerprintMismatch):
                raise failure("link_verification_failed") from None
            raise failure("link_unavailable") from None
        except (ValueError, RecursionError):
            raise failure("link_verification_failed") from None
        except (aiohttp.ClientError, OSError):
            raise failure("link_unavailable") from None


class LinkStore:
    """One private, versioned ledger. Never reconstruct authority after read failure."""

    def __init__(self, root):
        self.root = root
        self.path = root / "config" / "linked-instances" / "v1.json"

    def _read(self):
        if os.name == "nt":
            from .windows_files import directory
            with directory(self.path.parent, owned_root=self.root, create=False) as pinned:
                return pinned.read_private(self.path.name, limit=min(MAX_STATE, 1024 * 1024))
        with self.path.open("rb") as stream:
            return stream.read(MAX_STATE + 1)

    @contextmanager
    def transaction(self):
        try:
            from contextlib import ExitStack
            # Native private metadata has a 1 MiB read/publication bound. The
            # ledger must reject capacity before calling that same writer.
            limit = min(MAX_STATE, 1024 * 1024) if os.name == "nt" else MAX_STATE
            with ExitStack() as locks:
                if os.name == "nt":
                    from .windows_files import directory
                    pinned = locks.enter_context(directory(self.path.parent, owned_root=self.root, create=True))
                    locks.enter_context(pinned.lock_file(self.path.with_suffix(".lock").name))
                else:
                    self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                # The native private pin revalidates this same named object on
                # exit. Release the kernel lease without unlinking its identity.
                lock_options = {"preserve_lock_file": True} if os.name == "nt" else {}
                locks.enter_context(FileLock(self.path.with_suffix(".lock"), timeout=0, mode=0o600,
                                             **lock_options))
                try:
                    data = self._read()
                except FileNotFoundError:
                    data = None
                if data is None:
                    state = {"version": 1, "instanceId": uuid.uuid4().hex, "commands": {}, "links": {}}
                else:
                    state = json.loads(data)
                    if (len(data) > limit or type(state) is not dict
                            or type(state.get("version")) is not int or state["version"] != 1
                            or not re.fullmatch(IDENTITY, state.get("instanceId", ""))
                            or not all(type(state.get(key)) is dict for key in ("commands", "links"))):
                        raise failure("link_store_unavailable")
                before = _json(state)
                yield state
                after = _json(state)
                if len(after) > limit:
                    raise failure("link_capacity")
                if data is None or before != after:
                    write_private(self.path, after, owned_root=self.root)
                    if hasattr(os, "O_DIRECTORY"):
                        descriptor = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
                        try:
                            os.fsync(descriptor)
                        finally:
                            os.close(descriptor)
        except (OSError, Timeout, ValueError, TypeError, KeyError, RecursionError):
            raise failure("link_store_unavailable") from None


def _link(row):
    return {key: row[key] for key in ("grantId", "instanceId", "direction", "scope", "origin", "revoked")}


def _command(state, operation, args, *, create=False, reserve_revocation=False):
    identity = args["commandId"]
    digest = _digest(_json([operation, args]))
    saved = state["commands"].get(identity)
    if saved is not None:
        if saved["digest"] != digest:
            raise failure("link_command_conflict")
        return saved
    if create:
        # Never let ordinary commands or repeated revokes consume the first
        # revocation slot of an active grant.
        if len(state["commands"]) >= MAX_COMMANDS + (MAX_LINKS if reserve_revocation else 0):
            raise failure("link_capacity")
        saved = {"digest": digest}
        state["commands"][identity] = saved
    return saved


def _links_to(state, peer, direction):
    return [row for row in state["links"].values()
            if row["instanceId"] == peer and row["direction"] == direction]


def _active(rows):
    return [row for row in rows if not row["revoked"]]


def _reserve_join(state, saved):
    # Retain the same credential before the first network await and across a restart.
    occupied = len(state["links"]) + sum("pending" in cmd for cmd in state["commands"].values())
    if occupied >= MAX_LINKS:
        raise failure("link_capacity")
    saved["pending"] = {"credential": secrets.token_urlsafe(32), "id": uuid.uuid4().hex}


def _add_link(state, row):
    if _active(_links_to(state, row["instanceId"], row["direction"])):
        raise failure("link_already_linked")
    if len(state["links"]) >= MAX_LINKS:
        raise failure("link_capacity")
    if row["grantId"] in state["links"]:
        raise failure("link_command_conflict")
    state["links"][row["grantId"]] = row


def _new_link(grant_id, peer, direction, origin):
    return {"grantId": grant_id, "instanceId": peer, "direction": direction,
            "scope": "status", "origin": origin, "revoked": False}


def _leaf_fingerprint(root, config):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from . import tls
    # Existing app-owned leaf only. A changed key/leaf requires an explicit new
    # pair; no automatic trust-on-first-use or trust expansion on route changes.
    if config.get("tls") != LOCAL_TLS:
        raise failure("link_unsupported")
    try:
        if os.name == "nt":
            from .windows_files import directory
            with directory(tls.tls_dir(root), owned_root=root, create=False) as pinned:
                content = pinned.read_private("leaf.crt", limit=65536)
        else:
            with (tls.tls_dir(root) / "leaf.crt").open("rb") as stream:
                content = stream.read(65537)
        if len(content) > 65536:
            raise ValueError
        return x509.load_pem_x509_certificate(content).fingerprint(hashes.SHA256()).hex()
    except (OSError, ValueError):
        raise failure("link_unsupported") from None


class LinkedInstances:
    def clean_start_snapshot(self):
        from .clean_start_reset import private_snapshot, CleanStartUnchanged
        snapshot = private_snapshot(self.store.path, self.store.root)
        if snapshot['content'] is not None:
            state = json.loads(snapshot['content'])
            if (type(state) is not dict or state.get('version') != 1
                    or not isinstance(state.get('links'), dict) or not isinstance(state.get('commands'), dict)
                    or any('pending' in row for row in state['commands'].values())):
                raise CleanStartUnchanged('Resolve the pending installation-link operation before Start fresh.')
        return snapshot

    def clean_start(self, expected):
        from .clean_start_reset import require_snapshot
        if self.clean_start_snapshot() != expected:
            raise ValueError('Installation links changed. Preview Start fresh again.')
        if expected['content'] is None:
            return
        with self.store.transaction() as state:
            require_snapshot(self.store.path, self.store.root, expected)
            for row in state['links'].values():
                row['revoked'] = True
                row.pop('credential', None)
                row.pop('credentialDigest', None)
            for row in state['commands'].values():
                # Keep command identity and original results, but retire the
                # invitation's secret and prevent its command from issuing anew.
                if 'offer' in row:
                    row['offer'].pop('secret', None)
                    row['resetRevoked'] = True
                    row['expiresAt'] = 0
        from .reset_retention import _sync_directory
        _sync_directory(self.store.path.parent)

    def __init__(self, root, config, *, transport=None, clock=time.time):
        self.config = config
        self.origins = tuple(origin for origin in config["public_origins"] if origin.startswith("https://"))
        self.enabled = config.get("linked_instances") is True and bool(self.origins) and config.get("tls") == LOCAL_TLS
        self.store = LinkStore(root)
        self.generation = uuid.uuid4().hex
        self.transport = DirectTransport() if transport is None else transport
        self.clock = clock

    def require_enabled(self):
        if not self.enabled:
            raise failure("link_unsupported")

    def list(self, *, outgoing_only=False):
        self.require_enabled()
        with self.store.transaction() as state:
            return {"instanceId": state["instanceId"], "origins": [] if outgoing_only else list(self.origins),
                    "links": [_link(row) for row in state["links"].values()
                              if not outgoing_only or row["direction"] == "outgoing"]}

    def offer(self, args):
        if not record(args, commandId=COMMAND, origin=r".{1,300}"):
            raise failure("link_invalid")
        origin = _origin(args["origin"])
        if origin not in self.origins:
            raise failure("link_unsupported")
        with self.store.transaction() as state:
            saved = _command(state, "offer", args, create=True)
            if saved.get('resetRevoked'):
                raise failure('link_revoked')
            if "offer" not in saved:
                saved["offer"] = {"origin": origin, "instanceId": state["instanceId"],
                                  "fingerprint": _leaf_fingerprint(self.store.root, self.config),
                                  "secret": secrets.token_urlsafe(32)}
                saved["expiresAt"] = int(self.clock()) + OFFER_TTL
            code = _encode_offer(saved["offer"])
            expires = saved["expiresAt"]
        from qrcode import make
        from qrcode.image.pil import PilImage
        image = io.BytesIO()
        make(code, image_factory=PilImage, box_size=4, border=4).save(image, format="PNG")
        return {"code": code, "qrPayload": code, "expiresAt": expires,
                "qrPngBase64": base64.b64encode(image.getvalue()).decode()}

    async def join(self, args):
        if not record(args, commandId=COMMAND, code=r".{1,1100}"):
            raise failure("link_invalid")
        offer = _parse_offer(args["code"])
        with self.store.transaction() as state:
            if offer["instanceId"] == state["instanceId"]:
                raise failure("link_invalid")
            saved = _command(state, "join", args, create=True)
            if "result" in saved:
                return saved["result"]
            retry = "pending" in saved
            if not retry and "conflict" not in saved:
                # A new invitation is not permission to substitute a route
                # for a grant already retained here. Keep the refusal bound
                # to this command even if the existing link is later revoked.
                if _active(_links_to(state, offer["instanceId"], "outgoing")):
                    saved["conflict"] = True
                else:
                    _reserve_join(state, saved)
            conflict = saved.get("conflict") is True
            pending = saved.get("pending")
            requester = state["instanceId"]
        if conflict:
            raise failure("link_already_linked")
        route = DirectRoute(offer["origin"], offer["fingerprint"])
        try:
            receipt = await self.transport.enroll(route, {
                "instanceId": offer["instanceId"], "requesterId": requester, "enrollmentId": pending["id"],
                "proof": offer["secret"], "credentialDigest": _digest(pending["credential"].encode()),
            })
        except _EnrollmentPrecondition:
            # The saved reservation has no outcome for the previous dispatch.
            # A subsequent TLS/admission failure cannot settle it.
            if retry:
                raise failure("link_join_unconfirmed") from None
            raise
        except _EnrollmentRefused as exc:
            if exc.code == "link_already_linked":
                # The authenticated issuer refused before adding authority.
                # Retire only this exact sender reservation, not the active link.
                try:
                    with self.store.transaction() as state:
                        saved = _command(state, "join", args)
                        if saved is not None and "result" in saved:
                            return saved["result"]
                        if saved is not None and saved.get("pending") == pending and state["instanceId"] == requester:
                            saved["conflict"] = True
                            del saved["pending"]
                except AppError:
                    raise failure("link_join_unconfirmed") from None
            raise
        except (AppError, OSError):
            raise failure("link_join_unconfirmed") from None
        if (not record(receipt, grantId=IDENTITY, instanceId=IDENTITY)
                or receipt["instanceId"] != offer["instanceId"]):
            raise failure("link_join_unconfirmed")
        try:
            with self.store.transaction() as state:
                saved = _command(state, "join", args)
                if saved is not None and "result" in saved:
                    return saved["result"]
                if (saved is None or saved.get("pending") != pending
                        or state["instanceId"] != requester):
                    raise failure("link_join_unconfirmed")
                row = _new_link(receipt["grantId"], offer["instanceId"], "outgoing", route.origin)
                _add_link(state, {**row, "fingerprint": route.fingerprint, "credential": pending["credential"]})
                saved["result"] = row
                del saved["pending"]
                return row
        except AppError:
            # The issuer may already have granted access, and the local atomic
            # replacement may have happened even if the subsequent sync failed.
            raise failure("link_join_unconfirmed") from None

    def enroll(self, args, origin):
        if not record(args, instanceId=IDENTITY, requesterId=IDENTITY, enrollmentId=IDENTITY,
                      proof=SECRET, credentialDigest=DIGEST):
            raise failure("link_invalid")
        with self.store.transaction() as state:
            if args["instanceId"] != state["instanceId"]:
                raise failure("link_verification_failed")
            proof = args["proof"].encode()
            saved = next((row for row in state["commands"].values() if "offer" in row and not row.get('resetRevoked')
                          and hmac.compare_digest(row["offer"]["secret"].encode(), proof)), None)
            if not saved or saved["offer"]["origin"] != origin:
                raise failure("link_offer_expired")
            digest = _digest(_json(args))
            if "enrollment" in saved:
                prior = saved["enrollment"]
                if not hmac.compare_digest(prior["digest"], digest):
                    raise failure("link_offer_used")
                if state["links"][prior["grantId"]]["revoked"]:
                    raise failure("link_revoked")
                return {"grantId": prior["grantId"], "instanceId": state["instanceId"]}
            if "refusal" in saved:
                if not hmac.compare_digest(saved["refusal"], digest):
                    raise failure("link_offer_used")
            else:
                if self.clock() >= saved["expiresAt"]:
                    raise failure("link_offer_expired")
                if _active(_links_to(state, args["requesterId"], "incoming")):
                    saved["refusal"] = digest
                else:
                    grant_id = uuid.uuid4().hex
                    row = _new_link(grant_id, args["requesterId"], "incoming", None)
                    _add_link(state, {**row, "credentialDigest": args["credentialDigest"]})
                    saved["enrollment"] = {"digest": digest, "grantId": grant_id}
                    return {"grantId": grant_id, "instanceId": state["instanceId"]}
        raise failure("link_already_linked")

    def revoke(self, args):
        if not record(args, commandId=COMMAND, grantId=IDENTITY):
            raise failure("link_invalid")
        with self.store.transaction() as state:
            saved = _command(state, "revoke", args)
            if saved is not None:
                return saved["result"]
            row = state["links"].get(args["grantId"])
            if row is None:
                raise failure("link_not_found")
            saved = _command(state, "revoke", args, create=True, reserve_revocation=not row["revoked"])
            row["revoked"] = True
            row.pop("credential", None)
            row.pop("credentialDigest", None)
            saved["result"] = _link(row)
            return saved["result"]

    async def status(self, args):
        if not record(args, instanceId=IDENTITY):
            raise failure("link_invalid")
        identity = args["instanceId"]
        with self.store.transaction() as state:
            rows = _links_to(state, identity, "outgoing")
            active = _active(rows)
            if not active:
                raise failure("link_revoked" if rows else "link_not_found")
            if len(active) != 1:
                raise failure("link_ambiguous")
            row = active[0]
            requester = state["instanceId"]
        result = await self.transport.status(
            DirectRoute(row["origin"], row["fingerprint"]),
            {"instanceId": identity, "requesterId": requester, "grantId": row["grantId"]}, row["credential"])
        if (not record(result, instanceId=IDENTITY, generationId=IDENTITY, availability="online")
                or result["instanceId"] != identity):
            raise failure("link_verification_failed")
        with self.store.transaction() as state:
            if state["links"][row["grantId"]]["revoked"]:
                raise failure("link_revoked")
            if len(_active(_links_to(state, identity, "outgoing"))) != 1:
                raise failure("link_ambiguous")
        return result

    def peer_status(self, args, authorization):
        if not record(args, instanceId=IDENTITY, requesterId=IDENTITY, grantId=IDENTITY):
            raise failure("link_invalid")
        if not re.fullmatch("Bearer ali_" + SECRET, authorization):
            raise failure("link_revoked")
        digest = _digest(authorization.removeprefix("Bearer ali_").encode())
        with self.store.transaction() as state:
            row = state["links"].get(args["grantId"])
            if not (state["instanceId"] == args["instanceId"] and row and not row["revoked"]
                    and row["direction"] == "incoming" and row["scope"] == "status"
                    and row["instanceId"] == args["requesterId"]
                    and hmac.compare_digest(row["credentialDigest"], digest)):
                raise failure("link_revoked")
            if len(_active(_links_to(state, args["requesterId"], "incoming"))) != 1:
                raise failure("link_ambiguous")
            return {"instanceId": state["instanceId"], "generationId": self.generation, "availability": "online"}


async def agent_route(links, operation, args):
    # This adapter has no ambient owner credential, pair/revoke entry, or
    # access to a destination's app dispatcher.
    if operation != "get_state":
        raise failure("link_unsupported")
    if args == {"path": "/linkedInstances"}:
        return links.list(outgoing_only=True)
    if set(args) != {"target"}:
        raise failure("link_unsupported")
    links.require_enabled()
    return await links.status(args["target"])


async def _read_body(request):
    if request.content_type != "application/json" or request.headers.get("Content-Encoding", "identity") != "identity":
        raise failure("link_invalid")
    data = bytearray()
    async for chunk in request.content.iter_chunked(MAX_BODY):
        data.extend(chunk)
        if len(data) > MAX_BODY:
            raise failure("link_invalid")
    try:
        return json.loads(data)
    except (ValueError, RecursionError):
        raise failure("link_invalid") from None


def install(app, service):
    from .auth import allowed_origin

    links = service.linked_instances
    app["linked_instance_peer_paths"] = PEER_PATHS

    async def owner(request):
        # Only the owner control credential and regular authenticated browser
        # sessions get a history scope. Restricted/legacy devices never do.
        if (not request.get("history_scope") or not request.secure or not request.headers.get("Origin")
                or not allowed_origin(request)):
            raise failure("link_unsupported")
        links.require_enabled()
        args = await _read_body(request)
        operation = request.match_info["operation"]
        if operation == "list" and args == {}:
            result = links.list()
        elif operation == "offer":
            result = links.offer(args)
        elif operation == "join":
            result = await links.join(args)
        elif operation == "status":
            result = await links.status(args)
        elif operation == "revoke":
            result = links.revoke(args)
        else:
            raise failure("link_invalid")
        return web.json_response({"result": result})

    async def peer(request):
        links.require_enabled()
        if not request.secure or request.headers.get("Origin") or request.headers.get("Cookie"):
            raise failure("link_unsupported")
        try:
            origin = validate_origin(f"https://{request.host}")
        except ValueError:
            raise failure("link_unsupported") from None
        if origin not in links.origins:
            raise failure("link_unsupported")
        try:
            async with asyncio.timeout(5):
                args = await _read_body(request)
        except TimeoutError:
            raise failure("link_invalid") from None
        result = (links.enroll(args, origin) if request.path == PEER_PREFIX + "/enroll"
                  else links.peer_status(args, request.headers.get("Authorization", "")))
        return web.json_response({"result": result})

    app.router.add_post(PREFIX + "/{operation:list|offer|join|status|revoke}", owner)
    for path in sorted(PEER_PATHS):
        app.router.add_post(path, peer)
