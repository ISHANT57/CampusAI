"""The caller's IP as seen by the last trusted proxy (P1-16).

Behind Render, request.client.host is Render's proxy, so every anonymous
caller shared ONE rate-limit bucket: five failed logins anywhere locked out
/auth/login for everyone, and /chat's 120/minute was a global cap.

Each proxy APPENDS the address it received the connection from to
X-Forwarded-For, so entries are trustworthy only from the right: with N
trusted proxies, the Nth entry from the right is the real client and
everything left of it is client-written. N is TRUSTED_PROXY_HOPS. Too small is
safe (callers share a proxy's bucket again); too large lets clients spoof.
Verify it after deploy (DEPLOYMENT.md). Same logic as campusagent's
core/client_ip.py.

uvicorn's --proxy-headers is NOT used for this: with --forwarded-allow-ips='*'
it takes the LEFTMOST entry, which the client controls.
"""

from __future__ import annotations

import logging

from fastapi import Request

from app.core.config import settings

logger = logging.getLogger(__name__)


def client_ip(request: Request) -> str:
    peer = request.client.host if request.client else "unknown"
    hops = settings.trusted_proxy_hops
    if hops <= 0:
        return peer
    raw = request.headers.get("x-forwarded-for", "")
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    # Count only, never addresses: this is for verifying the hop count.
    logger.debug("client_ip_resolved xff_entries=%d trusted_proxy_hops=%d", len(entries), hops)
    if not entries:
        return peer
    return entries[-min(hops, len(entries))]
