"""Fail-closed trusted reverse-proxy validation and forwarded-header resolution."""
from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit

from aiohttp import web
from multidict import CIMultiDict

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_FORWARDING_HEADERS = (
    "Forwarded",
    "X-Forwarded-For",
    "X-Forwarded-Proto",
    "X-Forwarded-Host",
    "X-Forwarded-Port",
)


class ProxyHeaderError(ValueError):
    """Malformed or ambiguous forwarding headers from a trusted proxy."""


def normalize_ip(value: str) -> IPAddress:
    """Parse an IP literal, rejecting scope IDs and normalizing IPv4-mapped IPv6."""
    if not isinstance(value, str) or not value or not value.isascii() or value != value.strip() or "%" in value:
        raise ValueError("Invalid IP address.")
    addr = ipaddress.ip_address(value)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped
    return addr


def validate_trusted_proxy_entry(value: str) -> str:
    """Validate and canonicalize a single trusted proxy IP or CIDR entry."""
    if type(value) is not str or not value or not value.isascii() or value != value.strip():
        raise ValueError("trusted_proxies entries must be IP addresses or CIDR ranges.")
    if "%" in value:
        raise ValueError("trusted_proxies entries must not contain IPv6 zone/scope IDs.")
    if "/" in value:
        try:
            network = ipaddress.ip_network(value, strict=True)
        except ValueError as exc:
            raise ValueError(f"Invalid trusted_proxies CIDR range: {value}") from exc
        if str(network) != value:
            raise ValueError(f"trusted_proxies CIDR range must use canonical format: {value}")
        if isinstance(network, ipaddress.IPv6Network):
            mapped_root = ipaddress.IPv6Network("::ffff:0:0/96")
            if network.prefixlen == 0 or network.subnet_of(mapped_root) or mapped_root.subnet_of(network):
                if network.subnet_of(mapped_root):
                    v4_prefix = network.prefixlen - 96
                    if v4_prefix == 0:
                        raise ValueError("trusted_proxies must not include a wildcard network.")
                    v4_net = ipaddress.IPv4Network(
                        (network.network_address.ipv4_mapped, v4_prefix), strict=True
                    )
                    return str(v4_net)
                raise ValueError("trusted_proxies must not include a wildcard network.")
            return str(network)
        if network.prefixlen == 0:
            raise ValueError("trusted_proxies must not include a wildcard network.")
        return str(network)
    try:
        raw_addr = ipaddress.ip_address(value)
    except ValueError as exc:
        raise ValueError(f"Invalid trusted_proxies IP address: {value}") from exc
    if str(raw_addr) != value:
        raise ValueError(f"trusted_proxies IP address must use canonical format: {value}")
    addr = (
        raw_addr.ipv4_mapped
        if isinstance(raw_addr, ipaddress.IPv6Address) and raw_addr.ipv4_mapped is not None
        else raw_addr
    )
    if addr.is_unspecified:
        raise ValueError("trusted_proxies must not include an unspecified address (0.0.0.0 or ::).")
    return str(addr)


def validate_trusted_proxies(value) -> list[str]:
    """Validate and deduplicate the configured trusted_proxies list."""
    if not isinstance(value, list):
        raise ValueError("trusted_proxies must be a list of IP addresses or CIDR ranges.")
    return list(dict.fromkeys(validate_trusted_proxy_entry(item) for item in value))


def parse_trusted_networks(entries: list[str] | tuple[str, ...]) -> tuple[IPNetwork, ...]:
    """Compile validated trusted_proxies strings into IP network objects."""
    networks: list[IPNetwork] = []
    for entry in entries:
        canonical = validate_trusted_proxy_entry(entry)
        networks.append(ipaddress.ip_network(canonical, strict=True))
    return tuple(networks)


def peer_ip(request: web.BaseRequest) -> IPAddress | None:
    """Read the real TCP peer IP from transport peername (falling back only for mock tests)."""
    peername = request.transport.get_extra_info("peername") if request.transport is not None else None
    raw: str | None = None
    if isinstance(peername, tuple) and peername and isinstance(peername[0], str):
        raw = peername[0]
    elif peername is None:
        raw = request.remote
    else:
        return None
    if not raw:
        return None
    # Socket peername for link-local IPv6 may include a %zone suffix; strip only from OS peername.
    raw = raw.split("%", 1)[0]
    try:
        return normalize_ip(raw)
    except ValueError:
        return None


def matches_trusted_proxy(addr: IPAddress | None, networks: tuple[IPNetwork, ...]) -> bool:
    """Return True iff addr falls inside any configured trusted proxy network."""
    if addr is None or not networks:
        return False
    return any(addr.version == net.version and addr in net for net in networks)


def is_proxied(request: web.BaseRequest) -> bool:
    """Return True iff this request was accepted as forwarded through a trusted reverse proxy."""
    return bool(request.get("trusted_proxy_forwarded", False))


def _header_values(request: web.BaseRequest, name: str) -> list[str]:
    """Collect comma-split non-empty tokens across all header lines for `name`."""
    values: list[str] = []
    for raw in request.headers.getall(name, ()):
        for part in raw.split(","):
            token = part.strip()
            if not token:
                raise ProxyHeaderError(f"Invalid {name} header.")
            values.append(token)
    return values


def _single_header_value(request: web.BaseRequest, name: str) -> str | None:
    """Return the single value for a scalar forwarding header, rejecting multi-value ambiguity."""
    raw_lines = request.headers.getall(name, ())
    if not raw_lines:
        return None
    tokens = _header_values(request, name)
    if len(tokens) != 1:
        raise ProxyHeaderError(f"Ambiguous multiple {name} header values.")
    return tokens[0]


def _resolve_proto(request: web.BaseRequest) -> str:
    value = _single_header_value(request, "X-Forwarded-Proto")
    if value is None:
        return request.scheme
    if not value.isascii():
        raise ProxyHeaderError("Invalid X-Forwarded-Proto header.")
    proto = value.lower()
    if proto not in {"http", "https"}:
        raise ProxyHeaderError("Invalid X-Forwarded-Proto header.")
    return proto


def _parse_port(value: str, header_name: str) -> int:
    if (
        not value
        or not value.isascii()
        or not value.isdigit()
        or value.startswith("0")
        or len(value) > 5
    ):
        raise ProxyHeaderError(f"Invalid {header_name} header.")
    try:
        port = int(value)
    except ValueError as exc:
        raise ProxyHeaderError(f"Invalid {header_name} header.") from exc
    if not 1 <= port <= 65535:
        raise ProxyHeaderError(f"Invalid {header_name} header.")
    return port


def _resolve_port(request: web.BaseRequest) -> int | None:
    value = _single_header_value(request, "X-Forwarded-Port")
    if value is None:
        return None
    return _parse_port(value, "X-Forwarded-Port")


def _extract_host_port(candidate: str) -> int | None:
    if candidate.startswith("["):
        if "]" not in candidate:
            raise ProxyHeaderError("Invalid forwarded host header.")
        after = candidate.split("]", 1)[1]
        if not after:
            return None
        if not after.startswith(":"):
            raise ProxyHeaderError("Invalid forwarded host header.")
        return _parse_port(after[1:], "forwarded host")
    if ":" in candidate:
        if candidate.count(":") > 1:
            raise ProxyHeaderError("Invalid forwarded host header.")
        _, raw_port = candidate.rsplit(":", 1)
        return _parse_port(raw_port, "forwarded host")
    return None


def _resolve_host(request: web.BaseRequest, effective_scheme: str) -> str:
    from .deployment import validate_origin

    raw_host = _single_header_value(request, "X-Forwarded-Host")
    port_override = _resolve_port(request)
    candidate = raw_host if raw_host is not None else request.host
    if not candidate or not candidate.isascii() or any(ch.isspace() or ch in {"@", "/", "\\", "?", "#"} for ch in candidate):
        raise ProxyHeaderError("Invalid forwarded host header.")
    explicit_port = _extract_host_port(candidate)
    try:
        parsed = urlsplit(f"{effective_scheme}://{candidate}")
        parsed_port = parsed.port
    except ValueError as exc:
        raise ProxyHeaderError("Invalid forwarded host header.") from exc
    if parsed_port != explicit_port:
        raise ProxyHeaderError("Invalid forwarded host header.")
    if not parsed.hostname or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ProxyHeaderError("Invalid forwarded host header.")
    if explicit_port is not None and port_override is not None and explicit_port != port_override:
        raise ProxyHeaderError("Conflicting forwarded host port and X-Forwarded-Port.")
    effective_port = explicit_port if explicit_port is not None else port_override
    host_only = parsed.hostname
    if ":" in host_only:
        host_only = f"[{host_only}]"
    authority = f"{host_only}:{effective_port}" if effective_port is not None else host_only
    try:
        origin = validate_origin(f"{effective_scheme}://{authority}")
    except ValueError as exc:
        raise ProxyHeaderError("Invalid forwarded host header.") from exc
    return urlsplit(origin).netloc


def _resolve_client_ip(request: web.BaseRequest, networks: tuple[IPNetwork, ...]) -> str:
    """Validate every X-Forwarded-For hop and select the nearest untrusted hop right-to-left."""
    raw_lines = request.headers.getall("X-Forwarded-For", ())
    if not raw_lines:
        # Proxied request without X-Forwarded-For: never preserve loopback peer IP.
        return ""
    tokens = _header_values(request, "X-Forwarded-For")
    parsed_ips: list[IPAddress] = []
    for token in tokens:
        try:
            parsed_ips.append(normalize_ip(token))
        except ValueError as exc:
            raise ProxyHeaderError("Invalid IP address in X-Forwarded-For.") from exc
    for addr in reversed(parsed_ips):
        if not matches_trusted_proxy(addr, networks):
            return str(addr)
    # Every entry in X-Forwarded-For matched a trusted proxy; return the leftmost trusted hop
    # (the request remains marked trusted_proxy_forwarded=True so it never receives loopback privilege).
    return str(parsed_ips[0])


def resolve_proxied_request(request: web.Request, networks: tuple[IPNetwork, ...]) -> web.Request:
    """Resolve trusted reverse-proxy headers on `request`, returning an updated clone if proxied.

    - If `networks` is empty or the direct TCP peer is not in `networks`, all forwarding headers
      are ignored and `request["trusted_proxy_forwarded"] = False`.
    - If the direct TCP peer IS in `networks` and no forwarding headers are present, direct local
      semantics are preserved (`request["trusted_proxy_forwarded"] = False`).
    - If the direct TCP peer IS in `networks` and any forwarding header is present, headers are
      strictly validated and applied via `request.clone(...)` with `trusted_proxy_forwarded = True`.
      Malformed/ambiguous headers or an RFC 7239 `Forwarded` header fail closed with ProxyHeaderError.
    """
    if not networks:
        request["trusted_proxy_forwarded"] = False
        return request
    direct_peer = peer_ip(request)
    if not matches_trusted_proxy(direct_peer, networks):
        request["trusted_proxy_forwarded"] = False
        return request
    if not any(name in request.headers for name in _FORWARDING_HEADERS):
        request["trusted_proxy_forwarded"] = False
        return request
    if "Forwarded" in request.headers:
        raise ProxyHeaderError("RFC 7239 Forwarded header is not supported; use X-Forwarded-* headers.")
    if request._message.url.absolute:
        raise ProxyHeaderError("Absolute-form request targets are not permitted through a reverse proxy.")
    scheme = _resolve_proto(request)
    host = _resolve_host(request, scheme)
    client_remote = _resolve_client_ip(request, networks)
    clone_kwargs: dict = {
        "scheme": scheme,
        "host": host,
        "remote": client_remote,
    }
    if host != request.headers.get("Host"):
        updated_headers = CIMultiDict(request.headers)
        updated_headers["Host"] = host
        clone_kwargs["headers"] = updated_headers
    cloned = request.clone(**clone_kwargs)
    cloned["trusted_proxy_forwarded"] = True
    cloned["trusted_proxy_peer"] = str(direct_peer)
    return cloned
