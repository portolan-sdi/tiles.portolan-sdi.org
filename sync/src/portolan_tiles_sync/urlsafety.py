"""Shared URL-safety checks for every outbound request the sync job makes.

The sync job runs in CI with cloud credentials in its environment, and the
URLs it fetches (admin ``sources/`` files, the registry, STAC documents
they point to) can come from a pull request. Two layers, both narrow
("allowlist-shaped") rather than broad:

1. ``unsafe_url_reasons`` -- pure, syntactic, no I/O. Requires ``https``,
   no userinfo, no explicit port (not even 443), an ASCII authority with
   no ``%``/backslash/whitespace/control character, and a hostname that
   matches a strict "looks like a real public domain" shape: at least two
   labels, no empty label, no trailing dot, and an alphabetic top-level
   label. That last requirement alone excludes every dotted-decimal, hex
   or octal IPv4 spelling and every IPv6 literal -- none of those end in a
   letters-only label. A hostname is also rejected when its *top-level*
   label (the last one) is one of a fixed set of reserved/non-public
   names (``localhost``, ``local``, ``internal``, ``lan``, ``home``,
   ``corp``, ``intranet``, ``private``, ``test``, ``invalid``, ``onion``,
   ``arpa``) -- checked only in that position, so ``test.example.com`` is
   an ordinary public name and only ``x.test`` is refused.
2. ``assert_resolves_public`` -- resolves the hostname and requires every
   returned address (including one embedded in an IPv4-mapped, 6to4,
   Teredo, or NAT64 IPv6 address) to be globally routable (not loopback,
   not private, not link-local, not CGNAT, not multicast, not
   unique-local IPv6).

``ensure_safe_to_fetch`` runs both, short-circuiting before any DNS lookup
when the syntactic layer already fails.

**Limits, stated honestly**: this narrows, but does not eliminate,
DNS-rebinding. The HTTP client resolves the hostname again, independently,
when it actually makes the request; a sufficiently capable attacker
controlling DNS can serve a public address to this check's resolver and a
private one to the client's. Closing that gap completely would require
resolving inside the HTTP client and pinning the connection to the
address this module checked, which is out of scope here.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Sequence
from urllib.parse import urlsplit

_HOSTNAME_PATTERN = re.compile(
    r"(?=.{1,253}\Z)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}"
)

#: Top-level labels that mark a name as non-public (fix round 2, finding
#: 2: checked only as the hostname's *last* label -- the real top-level
#: domain -- never as any other label. ``test.example.com`` is an
#: ordinary public name; ``x.test`` is not. Checking every position would
#: refuse real publishers' hosts like ``tiles.local.example.com`` once
#: this same rule also guards the archive-fetch choke point.
_NON_PUBLIC_TOP_LEVEL_LABELS = frozenset(
    {
        "localhost",
        "local",
        "internal",
        "lan",
        "home",
        "corp",
        "intranet",
        "private",
        "test",
        "invalid",
        "onion",
        "arpa",
    }
)

_UNSAFE_AUTHORITY_CHARS = re.compile(r"[%\\\s\x00-\x1f\x7f]")

#: Whitespace or a control character ANYWHERE in the URL, not only in its
#: authority (fix round 1, C1: the authority check left a ``\n`` in the
#: path alone, and a control character in a URL has no legitimate use --
#: it is the shape header-injection takes). ``\s`` already covers NEL and
#: the Unicode line separators in a ``str`` pattern; the explicit ranges
#: are there so the intent does not depend on that.
_UNSAFE_URL_CHARS = re.compile(r"[\s\x00-\x1f\x7f-\x9f  ]")

Resolver = Callable[[str], Awaitable[Sequence[str]]]


def unsafe_url_reasons(url: str) -> list[str]:
    """Why ``url`` is unsafe to ever fetch, or ``[]`` if it's fine.

    Syntactic only -- never resolves DNS (see ``assert_resolves_public``
    for that layer).
    """
    reasons: list[str] = []
    try:
        parts = urlsplit(url)
    except ValueError:
        return ["not a valid URL"]

    if _UNSAFE_URL_CHARS.search(url):
        reasons.append("must not contain whitespace or a control character")

    if parts.scheme.lower() != "https":
        reasons.append("must use https")

    authority = url.split("://", 1)[1].split("/", 1)[0] if "://" in url else ""
    if _UNSAFE_AUTHORITY_CHARS.search(authority):
        reasons.append("authority contains a disallowed character")

    if parts.username is not None or parts.password is not None:
        reasons.append("must not contain userinfo")

    try:
        port = parts.port
    except ValueError:
        return [*reasons, "must have a valid port"]
    if port is not None:
        reasons.append("must not specify a port")

    try:
        hostname = parts.hostname
    except ValueError:
        return [*reasons, "must have a valid hostname"]
    if not hostname:
        reasons.append("must have a hostname")
        return reasons

    hostname = hostname.lower()
    if not hostname.isascii():
        reasons.append("hostname must be ASCII (use punycode for an internationalized name)")
        return reasons

    if not _HOSTNAME_PATTERN.fullmatch(hostname):
        reasons.append("hostname is not a valid public domain name")
        return reasons

    if hostname.rsplit(".", 1)[-1] in _NON_PUBLIC_TOP_LEVEL_LABELS:
        reasons.append("hostname's top-level label looks non-public (reserved)")

    return reasons


async def _system_resolver(hostname: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


#: The resolver used when none is passed explicitly. Tests patch this
#: module attribute (see ``tests/conftest.py``) so the default production
#: resolver is never weakened, and no test ever performs a real DNS
#: lookup.
DEFAULT_RESOLVER: Resolver = _system_resolver


#: Fix round 2, item 3: a resolver that hangs must fail fast, not hang
#: this check (and whatever called it) forever.
DEFAULT_RESOLVER_TIMEOUT_SECONDS = 5.0

#: RFC 6052's "Well-Known Prefix" for NAT64: the embedded address is the
#: low 32 bits. Not covered by ``IPv6Address.is_global`` (the prefix
#: itself is allocated, globally-routable address space), so checked
#: explicitly, alongside the IPv4-mapped/6to4/Teredo forms ``ipaddress``
#: already knows about.
_NAT64_WELL_KNOWN_PREFIX = ipaddress.IPv6Network("64:ff9b::/96")


def _embedded_ipv4_addresses(address: ipaddress.IPv6Address) -> list[ipaddress.IPv4Address]:
    """Every IPv4 address embedded in ``address`` (there may be more than
    one, e.g. Teredo encodes both a server and a client address), or
    ``[]`` if it doesn't embed one at all."""
    if address.ipv4_mapped is not None:
        return [address.ipv4_mapped]
    if address.sixtofour is not None:
        return [address.sixtofour]
    if address.teredo is not None:
        server, client = address.teredo
        return [server, client]
    if address in _NAT64_WELL_KNOWN_PREFIX:
        return [ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)]
    return []


async def assert_resolves_public(
    hostname: str,
    *,
    resolver: Resolver | None = None,
    timeout: float = DEFAULT_RESOLVER_TIMEOUT_SECONDS,
) -> list[str]:
    """Resolve ``hostname`` and return why it's unsafe, or ``[]`` if every
    returned address is globally routable.

    ``resolver`` defaults to ``DEFAULT_RESOLVER`` (the running loop's
    ``getaddrinfo``), looked up at call time so a test's monkeypatch of
    ``DEFAULT_RESOLVER`` always takes effect. A resolver that takes
    longer than ``timeout`` seconds is treated as a resolution failure,
    not awaited indefinitely.
    """
    resolve = resolver or DEFAULT_RESOLVER
    try:
        addresses = await asyncio.wait_for(resolve(hostname), timeout=timeout)
    except TimeoutError:
        return [f"could not resolve hostname: timed out after {timeout:g}s"]
    except Exception as exc:  # noqa: BLE001 - any resolution failure is unsafe
        return [f"could not resolve hostname: {type(exc).__name__}: {exc}"]

    if not addresses:
        return ["hostname did not resolve to any address"]

    reasons: list[str] = []
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            reasons.append(f"resolved address {address!r} is not a valid IP literal")
            continue
        if not ip.is_global or ip.is_multicast:
            reasons.append(f"resolved address {address!r} is not globally routable")
            continue
        if isinstance(ip, ipaddress.IPv6Address):
            for embedded in _embedded_ipv4_addresses(ip):
                if not embedded.is_global or embedded.is_multicast:
                    reasons.append(
                        f"resolved address {address!r} embeds a non-public IPv4 address"
                    )
                    break
    return reasons


async def ensure_safe_to_fetch(url: str, *, resolver: Resolver | None = None) -> list[str]:
    """The full check: syntactic first (no I/O), then resolution.

    Short-circuits before any DNS lookup when the syntactic layer alone
    already rejects ``url``.
    """
    reasons = unsafe_url_reasons(url)
    if reasons:
        return reasons
    hostname = urlsplit(url).hostname or ""
    return await assert_resolves_public(hostname, resolver=resolver)
