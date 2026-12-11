"""Fetch one URL and return its readable text.

The highest-risk tool in the project, for two independent reasons:

  SSRF        the URL comes from a model, which got it from a user or from
              another web page. "Fetch this URL" from inside a datacentre
              reaches the cloud metadata endpoint, the local network, and
              every internal service that trusts its own subnet.
  INJECTION   the returned text is fully attacker-controlled. Anyone can
              publish a page and get the agent to read it.

Both are mitigated, neither is solved:

  - Every hop is resolved to an IP and checked against private, loopback,
    link-local, multicast and reserved ranges -- and the socket is connected
    to the checked address, so DNS rebinding cannot swap it (net_guard.py). Redirects are followed manually
    so each hop is re-checked; a public URL that 302s to 169.254.169.254 is
    the classic bypass.
  - Only http/https. Not file://, gopher://, ftp://, data:.
  - Content is truncated, so an injected wall of text cannot dominate the
    prompt.
  - Response size is capped during streaming, not after, so a multi-gigabyte
    body cannot exhaust memory before the check runs.

Read-only is NOT containment on its own: a fetch is itself an action, and a
URL can carry data out in its query string. So the loop only lets web_read
fetch a URL from the user's goal or a web_search result (agent/egress.py,
M-26); anything an injected page or document asks it to fetch is refused.
"""

from __future__ import annotations

from urllib.parse import urlparse

import httpx
from campusai_llm.net_guard import NonPublicAddress, is_non_public, pinned_client, resolve_public
from pydantic import BaseModel, Field
from selectolax.parser import HTMLParser

from app.core.config import get_settings
from app.tools.base import ToolResult
from app.tools.registry import registry

MAX_CONTENT_CHARS = 8_000
MAX_BYTES = 4_000_000
MAX_REDIRECTS = 3
ALLOWED_SCHEMES = frozenset({"http", "https"})

# Stripped before text extraction: these carry no prose and are where injected
# instructions most often hide from a human reader.
_NOISE = "script, style, noscript, nav, header, footer, aside, form, svg, iframe"


class UnsafeURL(ValueError):
    """The URL points somewhere a server-side fetcher must not go."""


def _check_host(hostname: str) -> str:
    """Resolve a hostname and reject any non-public address.

    Resolution matters: a domain an attacker controls can simply have an A
    record pointing at 127.0.0.1 or 169.254.169.254, so validating the string
    alone proves nothing. And this check alone is not enough either -- the
    fetch must connect to the address checked here, not re-resolve (DNS
    rebinding). That is what pinned_client in _fetch_builtin guarantees.
    """
    try:
        resolve_public(hostname)
    except NonPublicAddress as e:
        raise UnsafeURL(str(e)) from e
    return hostname


def validate_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ALLOWED_SCHEMES:
        raise UnsafeURL(f"Only http and https are allowed, got {parsed.scheme or '(none)'!r}.")
    if not parsed.hostname:
        raise UnsafeURL("URL has no hostname.")
    _check_host(parsed.hostname)
    return url


def extract_text(html: str) -> str:
    tree = HTMLParser(html)
    for node in tree.css(_NOISE):
        node.decompose()
    body = tree.body or tree.root
    text = body.text(separator="\n", strip=True) if body else ""
    # Collapse the blank-line runs that stripping tags leaves behind.
    lines = [ln.strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


def fetch(url: str, timeout: float = 20.0) -> tuple[str, str]:
    """Read one URL. Returns (final_url, text).

    Two backends, chosen by config and invisible to the agent — the same
    pattern as the LLM providers:

      Firecrawl (if FIRECRAWL_API_KEY is set)
          Renders JavaScript and returns clean markdown. The built-in fetcher
          below reads raw HTML, which is an empty shell on a client-rendered
          site — and sitare.org is exactly that (a React/Vite app), so the one
          URL a Sitare student is most likely to paste is the one the built-in
          path fails on.

      Built-in (httpx + selectolax)
          No dependency, no third-party quota. Fine for server-rendered pages.

    The entry URL is validated for BOTH paths. That is defence in depth for
    Firecrawl — the request originates from THEIR servers, so the SSRF surface
    is theirs, but validating first means we never even ask them to fetch a
    private address, so the agent cannot be turned into a proxy to the internal
    network via Firecrawl either.
    """
    current = validate_url(url)
    if get_settings().firecrawl_api_key:
        return _fetch_via_firecrawl(current, timeout)
    return _fetch_builtin(current, timeout)


def _fetch_via_firecrawl(url: str, timeout: float) -> tuple[str, str]:
    """Scrape via Firecrawl, returning rendered markdown.

    Firecrawl follows redirects on its own infrastructure, so the manual
    per-hop revalidation the built-in path needs does not apply here — a
    redirect into a private address hits Firecrawl's network, not ours.
    """
    key = get_settings().firecrawl_api_key
    response = httpx.post(
        "https://api.firecrawl.dev/v1/scrape",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={
            "url": url,
            "formats": ["markdown"],
            # Strip nav/footer/ads server-side — the same noise extract_text
            # removes for the built-in path, and where injected instructions
            # most often hide.
            "onlyMainContent": True,
        },
        # Firecrawl renders JS, so it is slower than a raw GET. Its own scrape
        # can take a while; give it room but stay under the tool timeout.
        timeout=max(timeout, 45.0),
    )
    response.raise_for_status()
    body = response.json()
    if not body.get("success", True):
        raise UnsafeURL(f"Firecrawl could not read the page: {str(body.get('error'))[:160]}")

    data = body.get("data") or {}
    markdown = data.get("markdown") or ""
    final = (data.get("metadata") or {}).get("sourceURL") or url
    return final, markdown[:MAX_CONTENT_CHARS]


def _fetch_builtin(url: str, timeout: float = 20.0) -> tuple[str, str]:
    """Follow redirects MANUALLY, validating every hop.

    httpx's follow_redirects=True would validate only the first URL — and the
    whole point of an SSRF redirect attack is that hop 1 is a perfectly public
    address.
    """
    current = validate_url(url)

    # Pinned: every connection, including each redirect hop, dials only an
    # address checked at connect time (core/net_guard.py, P0-5).
    with pinned_client(timeout=timeout, follow_redirects=False) as client:
        for _ in range(MAX_REDIRECTS + 1):
            with client.stream("GET", current, headers={"User-Agent": "CampusBrainAgent/0.1"}) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise UnsafeURL("Redirect without a Location header.")
                    current = validate_url(str(response.url.join(location)))
                    continue

                response.raise_for_status()
                content_type = response.headers.get("content-type", "")
                if not any(t in content_type for t in ("text/html", "text/plain", "application/xhtml")):
                    raise UnsafeURL(f"Unsupported content type: {content_type or 'unknown'}")

                # Capped DURING streaming. Checking Content-Length afterwards
                # trusts a header the server controls, and reading first then
                # checking defeats the purpose.
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BYTES:
                        break
                    chunks.append(chunk)
                raw = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")

            text = extract_text(raw) if "html" in content_type else raw
            return current, text[:MAX_CONTENT_CHARS]

    raise UnsafeURL(f"Too many redirects (more than {MAX_REDIRECTS}).")


class WebReadArgs(BaseModel):
    url: str = Field(
        max_length=2000,
        description="The full URL to fetch, including https://.",
    )


@registry.register(
    description=(
        "Fetch one specific web page and return its readable text. Use this when "
        "the user gives you a URL directly, or when a web_search result needs to be "
        "read in full. Requires a complete URL including https://. Returns the "
        "page's text content only."
    ),
    # Generous: Firecrawl renders JavaScript before returning, which is slower
    # than a raw GET. Harmless for the built-in path, which returns in under a
    # second and never approaches this.
    timeout_s=55.0,
)
def web_read(args: WebReadArgs) -> ToolResult:
    try:
        final_url, text = fetch(args.url)
    except UnsafeURL as e:
        # A failure, not `unavailable`: the URL itself is the problem, so the
        # agent should try a different one rather than wait and retry.
        return ToolResult.failure(str(e))
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        # A Firecrawl quota/outage (402/429/5xx) is the TOOL being unavailable,
        # not the URL being bad — so the agent should say so rather than
        # conclude the page is unreadable. A genuine 4xx from the target page
        # is a real read failure.
        if status in (402, 408, 429) or status >= 500:
            return ToolResult.down(f"The page reader is temporarily unavailable (HTTP {status}).")
        return ToolResult.failure(f"{args.url} returned HTTP {status}.")
    except httpx.HTTPError as e:
        if is_non_public(e):
            return ToolResult.failure(f"{args.url} resolves to a non-public address; not fetched.")
        return ToolResult.down(f"Could not reach {args.url}: {type(e).__name__}")

    if not text.strip():
        return ToolResult.success("", count=0, url=final_url, rendered="(the page had no readable text)")

    return ToolResult.success(
        text,
        count=len(text),
        url=final_url,
        rendered=f"{final_url}\n\n{text}",
    )
