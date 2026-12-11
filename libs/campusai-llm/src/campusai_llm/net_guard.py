"""Outbound connections that can only reach public addresses -- checked AT
CONNECT TIME, on the address actually dialled.

WHY THE OLD CHECK WAS NOT ENOUGH (P0-5, P1-9):
web_read and the custom provider base URL both did

    getaddrinfo(host) -> every address public?  -> httpx.get(url)

and httpx then resolved the hostname AGAIN to connect. A DNS-rebinding domain
answers the first lookup with a public address and the second with
169.254.169.254 or 10.0.0.5 (TTL 0), so the check passes and the connection
goes inside. Classic time-of-check / time-of-use.

THE FIX: resolve once, validate, and connect the socket to THAT address.
`PinnedBackend` replaces httpcore's network backend, the one place every
connection is opened, so this covers redirects, keep-alive reconnects and
anything else that dials. TLS is unaffected: httpcore runs the handshake on the
returned stream with server_hostname = the URL's host, so SNI and certificate
checks still use the name, not the IP.

The string-level checks (url_guard, web_read.validate_url) stay: they give an
early, readable error. This module is what makes them true.
"""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Iterable
from typing import Any

import httpcore
import httpx


class NonPublicAddress(httpcore.ConnectError):
    """The host resolved to an address outside the public internet.

    A ConnectError subclass so every caller that already handles "could not
    connect" degrades gracefully. httpx re-raises it as httpx.ConnectError with
    this as __cause__; `is_non_public` recognises it.
    """


def _allowed(ip: ipaddress.IPv4Address | ipaddress.IPv6Address, allow_loopback: bool,
             allow_private: bool = False) -> bool:
    # is_global is False for private, loopback, link-local, multicast, reserved
    # and unspecified ranges: an allow-list, not a deny-list that misses one.
    if (allow_loopback or allow_private) and ip.is_loopback:
        return True
    # An IPv4-mapped IPv6 address (::ffff:10.0.0.1) is judged as the IPv4 it is.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return _allowed(ip.ipv4_mapped, allow_loopback, allow_private)
    # allow_private (M-32): an OPERATOR-configured model server on the same
    # private network (Ollama as a compose service). Never link-local: that
    # range holds the cloud metadata endpoint (169.254.169.254), which no
    # model server lives on.
    if allow_private and ip.is_private and not (ip.is_link_local or ip.is_unspecified or ip.is_multicast):
        return True
    return ip.is_global


def resolve_public(host: str, port: int | None = None, *, allow_loopback: bool = False,
                   allow_private: bool = False) -> list[str]:
    """Resolve `host` and return its addresses, refusing if ANY is non-public.

    All, not any: a name with one public and one private record must not be
    usable, or the connect step's choice of address decides safety.
    """
    try:
        infos = socket.getaddrinfo(host, port)
    except socket.gaierror as e:
        raise NonPublicAddress(f"Could not resolve {host}.") from e

    addresses: list[str] = []
    for info in infos:
        addr = str(info[4][0])
        ip = ipaddress.ip_address(addr.split("%", 1)[0])  # drop an IPv6 zone id
        if not _allowed(ip, allow_loopback, allow_private):
            raise NonPublicAddress(
                f"{host} resolves to the non-public address {ip}, which will not be contacted."
            )
        if addr not in addresses:
            addresses.append(addr)
    if not addresses:
        raise NonPublicAddress(f"{host} has no addresses.")
    return addresses


class PinnedBackend(httpcore.SyncBackend):
    """httpcore network backend that dials only validated public addresses."""

    def __init__(self, *, allow_loopback: bool = False, allow_private: bool = False) -> None:
        self.allow_loopback = allow_loopback
        self.allow_private = allow_private

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        addresses = resolve_public(host, port, allow_loopback=self.allow_loopback,
                                   allow_private=self.allow_private)
        last: Exception | None = None
        for address in addresses:
            try:
                return super().connect_tcp(
                    address, port, timeout=timeout,
                    local_address=local_address, socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as e:
                last = e
        assert last is not None
        raise last

    def connect_unix_socket(self, *args: Any, **kwargs: Any) -> httpcore.NetworkStream:
        raise NonPublicAddress("Unix sockets are not allowed.")


def pinned_client(*, timeout: float, allow_loopback: bool = False, allow_private: bool = False,
                  **kwargs: Any) -> httpx.Client:
    """An httpx.Client whose every connection goes through PinnedBackend.

    trust_env=False: an HTTP(S)_PROXY in the environment would make httpx dial
    the proxy instead, and the proxy would resolve the target itself, past
    this check.
    """
    transport = httpx.HTTPTransport()
    # httpx 0.27 has no public way to pass a network backend; the pool reads
    # this attribute each time it opens a connection. Asserted, so an httpx
    # upgrade that renames it fails loudly at construction, not silently.
    pool = transport._pool
    assert hasattr(pool, "_network_backend"), "httpx/httpcore internals changed"
    pool._network_backend = PinnedBackend(allow_loopback=allow_loopback, allow_private=allow_private)
    return httpx.Client(timeout=timeout, transport=transport, trust_env=False, **kwargs)


def is_non_public(exc: BaseException) -> bool:
    """True if `exc` (or anything it was raised from) is a NonPublicAddress."""
    current: BaseException | None = exc
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        if isinstance(current, NonPublicAddress):
            return True
        visited.add(id(current))
        current = current.__cause__ or current.__context__
    return False
