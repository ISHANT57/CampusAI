"""The caller's IP address, as seen by the LAST proxy we trust.

WHY NOT request.client.host:
The Dockerfile runs uvicorn with --proxy-headers --forwarded-allow-ips='*'
(needed so request.url.scheme is https behind Render's TLS edge). With "*"
uvicorn sets request.client.host to the LEFTMOST X-Forwarded-For entry
(uvicorn/middleware/proxy_headers.py: `if self.always_trust: return hosts[0]`).
The leftmost entry is whatever the client sent:

    curl -H 'X-Forwarded-For: 6.6.6.6' https://api...
    -> X-Forwarded-For: 6.6.6.6, <real client>      (the proxy appends)
    -> request.client.host == "6.6.6.6"

so every per-IP control — rate limits, the trial per-IP quota — could be
escaped by changing one header.

Each proxy APPENDS the address it received the connection from. Entries are
trustworthy only from the right: with N trusted proxies in front of the app,
the Nth entry from the right is the address the outermost trusted proxy saw,
i.e. the real client. Everything to its left is client-controlled.

N is `trusted_proxy_hops` and depends on the platform, so it is a setting, not
a guess baked into code. A too-SMALL N is safe (it yields a proxy address, so
users are lumped together but nobody can spoof); a too-LARGE N reintroduces the
spoof. The deploy runbook verifies it: send one fake X-Forwarded-For entry and
read the `xff_entries` count logged at DEBUG.
"""

from __future__ import annotations

import logging

from fastapi import Request

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    hops = get_settings().trusted_proxy_hops
    if hops <= 0:
        return peer

    raw = request.headers.get("x-forwarded-for", "")
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    # Count only, never the addresses: this is for verifying the hop count.
    logger.debug("client_ip_resolved xff_entries=%d trusted_proxy_hops=%d", len(entries), hops)
    if not entries:
        return peer
    # Fewer entries than hops: the leftmost is the closest to the client that
    # any trusted proxy recorded.
    return entries[-min(hops, len(entries))]
