"""Identity resolution for the API, and the endpoint that hands a token out.

WHY THIS EXISTS: third-party cookies are dying.

The frontend (vercel.app) and API (onrender.com) are different sites, so the
identity cookie must be SameSite=None — a THIRD-PARTY cookie. Incognito, Brave,
Firefox strict mode, "block third-party cookies", and soon Chrome by default
all refuse it. When it is refused the cookie never sets, every request looks
like a new visitor, and the run-owned-by-identity check 404s the stream.
"Works in one profile, not another" is exactly that.

So identity is resolved from THREE sources, in order:

  1. X-Identity header     — normal fetch requests carry it
  2. ?token= query param   — EventSource cannot send headers, only a URL
  3. the cookie            — still works where third-party cookies are allowed

The token lives in the frontend's localStorage, which is always first-party and
always permitted. GET /identity issues one.

The token is signed but not a high-value secret: it grants read access to one
browser's OWN runs (its own goals), and clearing it only loses local history.
It does appear in the SSE URL, so it can land in access logs — an accepted
trade for EventSource, which offers no other way to authenticate.
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel

from app.core.identity import (
    COOKIE_NAME,
    MAX_AGE_SECONDS,
    Identity,
    InvalidIdentity,
    issue,
    needs_refresh,
    refresh,
    verify,
)
from app.core.rate_limit import check_mint_allowed

router = APIRouter(prefix="/identity", tags=["identity"])

IDENTITY_INVALID = "identity_invalid"


def token_from_request(request: Request) -> str | None:
    return (
        request.headers.get("X-Identity")
        or request.query_params.get("token")
        or request.cookies.get(COOKIE_NAME)
    )


def _explicit_token(request: Request) -> str | None:
    """A token the client sent on purpose (header or query), as opposed to a
    cookie the browser attached on its own."""
    return request.headers.get("X-Identity") or request.query_params.get("token")


def _set_cookie(request: Request, response: Response, identity: Identity) -> None:
    # A bonus path for browsers that accept third-party cookies, not the one
    # the app depends on. SameSite=None+Secure only over HTTPS (Render
    # terminates TLS, uvicorn --proxy-headers restores the scheme).
    cross_site = request.url.scheme == "https"
    response.set_cookie(
        COOKIE_NAME,
        identity.token,
        max_age=MAX_AGE_SECONDS,
        httponly=True,
        samesite="none" if cross_site else "lax",
        secure=cross_site,
    )


def _mint(request: Request, response: Response) -> Identity:
    # Minting is what a script rotating identities needs; cap it per IP.
    check_mint_allowed(request)
    identity = issue()
    _set_cookie(request, response, identity)
    return identity


def current_identity(request: Request, response: Response) -> Identity:
    """Resolve the caller's identity. Set as a dependency, not middleware, so
    every endpoint that counts against an identity says so in its signature.

    - valid token (header, query or cookie): that identity
    - no token at all: a new identity (cookie-only clients, first contact)
    - an explicit (header/query) token that does not verify -- expired, or the
      APP_SECRET was rotated: 401 identity_invalid (P1-8).

    That last case used to mint silently. The new token only went out as a
    cookie, which most browsers now block, so the frontend kept sending the
    stale token: every request became a different identity, a run created in
    one request was a 404 in the next, and the mint limit ran out. The 401
    tells the client to fetch a fresh token from GET /identity and retry.

    A stale *cookie* (no header/query) still re-mints: the new cookie replaces
    it, so that path heals itself.
    """
    try:
        return verify(token_from_request(request))
    except InvalidIdentity:
        if _explicit_token(request):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail={
                    "message": "Your browser session expired. Get a new one from GET /identity.",
                    "reason": IDENTITY_INVALID,
                },
            ) from None
        return _mint(request, response)


IDENTITY_HEADER_REQUIRED = "identity_header_required"


def header_identity(request: Request, response: Response) -> Identity:
    """current_identity for endpoints that CHANGE a run, such as cancel.

    The token must come in the X-Identity header. A cookie alone is refused
    (M-19, audit §2.5). The cookie is SameSite=None, so a page on any other
    site can make the browser send it with a plain form POST. A form cannot
    set a custom header, and a script that tries needs a CORS preflight,
    which this API only answers for the frontend's origin. So requiring the
    header stops cross-site requests without a separate CSRF token.

    The frontend already sends X-Identity on every fetch (src/api/client.ts).
    """
    if not request.headers.get("X-Identity"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "message": "Send your identity token in the X-Identity header to change a run.",
                "reason": IDENTITY_HEADER_REQUIRED,
            },
        )
    return current_identity(request, response)


class IdentityResponse(BaseModel):
    token: str


@router.get("", response_model=IdentityResponse)
def get_identity(request: Request, response: Response) -> IdentityResponse:
    """Return this browser's identity token: the refresh endpoint.

    The frontend calls this on load and stores the token in localStorage, then
    sends it explicitly on every request. That is what makes the app work
    where third-party cookies are blocked.

    - valid token, recently issued: the SAME token
    - valid token older than REFRESH_AFTER: a re-issued token for the SAME
      subject, so history and runs carry over and an active browser never
      expires
    - invalid or missing token: a new identity (rate limited per IP)
    """
    try:
        identity = verify(token_from_request(request))
    except InvalidIdentity:
        return IdentityResponse(token=_mint(request, response).token)
    if needs_refresh(identity):
        identity = refresh(identity)
        _set_cookie(request, response, identity)
    return IdentityResponse(token=identity.token)
