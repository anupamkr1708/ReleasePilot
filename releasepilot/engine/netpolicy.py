"""Where the engine may connect.

Every allowed origin is resolved once, every returned address is checked, and the
connection is pinned to the checked address. HTTP evidence connects to that address
directly; the browser receives resolver rules that map each allowed host to it and
every other name to nothing. Resolver rules act on hosts, not ports: another port on
an allowed address is stopped only by the origin checks, not at the socket.
"""

from __future__ import annotations

import ipaddress
import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from .budget import remaining
from .errors import PolicyError
from .spec import Connection

Resolver = Callable[[str, int], list[str]]
Address = ipaddress.IPv4Address | ipaddress.IPv6Address
METADATA = frozenset(ipaddress.ip_address(a) for a in ("169.254.169.254", "fd00:ec2::254", "100.100.100.200"))
DEFAULT_PORT = {"http": 80, "https": 443}


def system_resolver(host: str, port: int) -> list[str]:
    # Literal hosts need no resolver. Put potentially blocking libc DNS in a
    # disposable child so timeout kills and reaps the lookup, even on shutdown.
    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        pass
    code = (
        "import json,socket,sys; print(json.dumps(sorted({v[4][0] for v in "
        "socket.getaddrinfo(sys.argv[1],int(sys.argv[2]),type=socket.SOCK_STREAM)})))"
    )
    try:
        found = json.loads(
            subprocess.check_output(
                [sys.executable, "-I", "-c", code, host, str(port)],
                timeout=remaining(2),
                stderr=subprocess.DEVNULL,
            )
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise PolicyError("unresolvable_host", f"{host!r} could not be resolved") from exc
    return [str(ip) for ip in found]


@dataclass(frozen=True)
class Origin:
    scheme: str
    host: str
    port: int

    def __str__(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        suffix = "" if self.port == DEFAULT_PORT[self.scheme] else f":{self.port}"
        return f"{self.scheme}://{host}{suffix}"


def origin_of(url: str) -> Origin:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise PolicyError("invalid_url", "URL cannot be parsed") from exc
    if parts.scheme not in DEFAULT_PORT or not parts.hostname:
        raise PolicyError("invalid_url", "only absolute http(s) URLs are allowed")
    if parts.username is not None or parts.password is not None:
        raise PolicyError("credentials_in_url", "URLs must not carry credentials")
    host = parts.hostname
    if any(c in host for c in "*, \\") or not host.isascii():
        raise PolicyError("invalid_url", "host contains unsupported characters")
    return Origin(parts.scheme, host, port or DEFAULT_PORT[parts.scheme])


def check_address(address: str, environment: str, private: list[str]) -> Address:
    ip: Address = ipaddress.ip_address(address.split("%")[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip in METADATA or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        raise PolicyError("forbidden_address", f"{ip} is never a permitted destination")
    if ip.is_loopback:
        if environment != "local":
            raise PolicyError("loopback_refused", "loopback is for the local environment only")
        return ip
    if any(ip in ipaddress.ip_network(net) for net in private):
        if environment == "production":
            raise PolicyError("private_refused", "production profiles cannot trust private ranges")
        return ip
    if not ip.is_global:
        raise PolicyError("private_address", f"{ip} is not public and not explicitly trusted")
    return ip


@dataclass(frozen=True)
class Pinned:
    origin: Origin
    address: str

    def url(self, path: str) -> str:
        host = f"[{self.address}]" if ":" in self.address else self.address
        return f"{self.origin.scheme}://{host}:{self.origin.port}{path}"

    @property
    def host_header(self) -> str:
        return str(self.origin).split("://", 1)[1]


def pin(connection: Connection, environment: str, resolver: Resolver = system_resolver) -> list[Pinned]:
    """Validate and pin every allowed origin. The base URL's pin is returned first."""
    base = origin_of(connection.base_url)
    split = urlsplit(connection.base_url)
    if split.path not in ("", "/") or split.query or split.fragment:
        raise PolicyError("invalid_base_url", "base_url must be an origin without a path")
    for net in connection.allowed_private_cidrs:
        try:
            parsed = ipaddress.ip_network(net)
        except ValueError as exc:
            raise PolicyError("invalid_cidr", f"{net!r} is not a network") from exc
        if parsed.prefixlen < 8:
            raise PolicyError("cidr_too_broad", f"{net} trusts too much of the address space")
    origins = [origin_of(o) for o in connection.allowed_origins]
    if base not in origins:
        raise PolicyError("base_not_allowed", "base_url must be listed in allowed_origins")
    pins: list[Pinned] = []
    addresses_by_host: dict[str, str] = {}
    for origin in [base, *[o for o in origins if o != base]]:
        found = resolver(origin.host, origin.port)
        if not found:
            raise PolicyError("unresolvable_host", f"{origin.host!r} has no address")
        checked = [check_address(a, environment, connection.allowed_private_cidrs) for a in found]
        if origin.scheme != "https":
            trusted = all(
                ip.is_loopback or any(ip in ipaddress.ip_network(n) for n in connection.allowed_private_cidrs)
                for ip in checked
            )
            if environment != "local" or not trusted:
                raise PolicyError("https_required", f"{origin} must use https")
        chosen = addresses_by_host.setdefault(
            origin.host, str(sorted(checked, key=lambda ip: (ip.version, int(ip)))[0])
        )
        pins.append(Pinned(origin, chosen))
    return pins


def resolver_rules(pins: list[Pinned]) -> str:
    """Chromium --host-resolver-rules value: allowed hosts only, at their checked address.

    The first matching MAP wins, so the catch-all must be last.
    """
    rules: list[str] = []
    for p in pins:
        host = p.origin.host
        literal = f"[{host}]" if ":" in host else host
        target = f"[{p.address}]" if ":" in p.address else p.address
        rule = f"EXCLUDE {literal}" if host == p.address else f"MAP {literal} {target}"
        if rule not in rules:
            rules.append(rule)
    return ", ".join([*rules, "MAP * ~NOTFOUND"])
