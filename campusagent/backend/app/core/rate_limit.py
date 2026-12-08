"""API rate limiting.

POST /runs is unauthenticated and starts LLM work. Without a limit it is
trivially scriptable — and even in BYOK mode, where the caller pays for the
inference, a script can still fill the database, exhaust the connection pool,
and monopolise the single Render instance.

KEYED BY IDENTITY, NOT IP.
Sitare students sit behind campus NAT. An IP-keyed limit treats the whole
university as one caller, which is the exact failure Project 1 documented:

    "a whole campus behind one NAT is a single IP. 20/minute would have meant
     20 questions per minute for the entire college."
                              - CollegeRag backend/app/api/v1/chat.py

The signed identity token gives a per-browser key instead. It is not
authentication — a cookie can be cleared — but it converts "one student breaks
it for everyone" into "one browser has to work at it", and IP remains the
fallback for a client that sends no token at all.

M-04 (P0-4) closed three holes in that design:

1. The key read only the COOKIE. The frontend sends the token as an
   X-Identity header (third-party cookies are blocked in many browsers), so
   real users all fell back to the shared IP bucket.
2. Identities were minted without limit, so a script could take a fresh
   identity -- and a fresh 10/minute -- per request. Minting is now limited per
   IP, and run creation also has a per-IP ceiling above the per-identity one.
3. "IP" was the leftmost X-Forwarded-For entry, which the client writes. See
   core/client_ip.py.
"""

from __future__ import annotations

from fastapi import HTTPException, Request, status
from limits import parse
from slowapi import Limiter

from app.core.client_ip import client_ip
from app.core.identity import COOKIE_NAME, InvalidIdentity, verify


def _token(request: Request) -> str | None:
    # Same order as identity_dep.token_from_request (header, query, cookie);
    # duplicated rather than imported to keep core/ free of api/ imports.
    return (
        request.headers.get("X-Identity")
        or request.query_params.get("token")
        or request.cookies.get(COOKIE_NAME)
    )


def ip_key(request: Request) -> str:
    return f"ip:{client_ip(request)}"


def rate_limit_key(request: Request) -> str:
    """Per-browser when an identity token verifies, per-IP otherwise.

    A tampered token deliberately falls through to IP rather than being
    rejected: an attacker who forges garbage should not be able to opt OUT of
    rate limiting by sending an invalid token.
    """
    try:
        identity = verify(_token(request))
        return f"id:{identity.key}"
    except InvalidIdentity:
        return ip_key(request)


# No storage_uri: slowapi defaults to in-memory counters, which is correct for
# a single Render instance. With more than one process these become per-process
# and under-limit in aggregate -- that is the point at which a shared store
# (Upstash Redis free tier) earns its keep.
#
# ponytail: in-memory counters, single instance. Swap for a shared store at
# instance #2.
limiter = Limiter(key_func=rate_limit_key)

# Starting a run is expensive: it holds a background task, a database session,
# and several provider calls. This is deliberately loose enough not to annoy a
# real user exploring the tool, and tight enough to stop a script.
RUN_CREATE_LIMIT = "10/minute"
# Ceiling for ALL identities behind one IP. A campus NAT shares it, so it is
# well above one person's use; a script rotating identities hits it.
RUN_CREATE_IP_LIMIT = "60/minute"
# Reads are cheap and a browser polls them while watching a run.
RUN_READ_LIMIT = "120/minute"
# New identities per IP. A real browser mints once and keeps the token in
# localStorage, so 20 new browsers a minute behind one NAT is generous.
IDENTITY_MINT_LIMIT = "20/minute"
_MINT = parse(IDENTITY_MINT_LIMIT)


def check_mint_allowed(request: Request) -> None:
    """Count one identity mint against the caller's IP; 429 past the ceiling.

    Called where identities are minted (identity_dep.current_identity), not as
    a route decorator: every endpoint that resolves an identity can mint one,
    and a returning visitor with a valid token must not be counted at all --
    a decorator sees neither distinction. It shares the limiter's storage, so
    limiter.reset() clears it too.
    """
    if not limiter.enabled:
        return
    if not limiter.limiter.hit(_MINT, "identity-mint", ip_key(request)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many new sessions from this network ({IDENTITY_MINT_LIMIT}). "
            "Try again in a minute.",
        )
