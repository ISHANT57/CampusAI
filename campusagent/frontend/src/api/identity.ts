// Anonymous identity, stored in localStorage and sent explicitly.
//
// Not a cookie, deliberately. The frontend (vercel.app) and API (onrender.com)
// are different sites, so a cookie has to be SameSite=None — a third-party
// cookie, which Incognito, Brave, Firefox strict, and "block third-party
// cookies" all refuse. That is why the app worked in one browser profile and
// not another. localStorage is always first-party and always permitted, so a
// token kept there and sent by hand works everywhere.

const BASE = import.meta.env.VITE_API_BASE_URL ?? "";
const KEY = "campusagent.identity";

let inflight: Promise<string> | null = null;

export function storedToken(): string | null {
  try {
    return localStorage.getItem(KEY);
  } catch {
    return null;
  }
}

export function clearIdentity(): void {
  try {
    localStorage.removeItem(KEY);
  } catch {
    // Storage blocked: nothing stored to clear.
  }
}

/**
 * GET /identity, presenting the current token if there is one. The backend
 * returns the same token, a refreshed one for the same browser (older than a
 * week: history is kept), or a new identity if the old one is expired or was
 * signed with a rotated secret (P1-8). Whatever comes back is stored.
 *
 * Raw fetch, NOT the api client: the client calls this, so routing it back
 * through the client would recurse. The in-flight promise is memoised so two
 * early requests racing on load do not mint two identities.
 */
function fetchIdentity(): Promise<string> {
  if (!inflight) {
    const current = storedToken();
    inflight = fetch(`${BASE}/api/v1/identity`, {
      headers: current ? { "X-Identity": current } : {},
      // credentials so the backend can also honour an existing cookie where
      // one is allowed, returning the SAME identity rather than a new one.
      credentials: "include",
    })
      .then((r) => {
        // A 429 (too many new sessions from this network) has no token. Without
        // this check the string "undefined" would be stored as the identity.
        if (!r.ok) throw new Error(`identity request failed: ${r.status}`);
        return r.json();
      })
      .then((d: { token: string }) => {
        try {
          localStorage.setItem(KEY, d.token);
        } catch {
          // Storage blocked (rare). The token still works for this page load;
          // it just will not persist across a reload.
        }
        inflight = null;
        return d.token;
      })
      .catch((e) => {
        inflight = null;
        throw e;
      });
  }
  return inflight;
}

/** Ensure a token exists, returning it. Fetches one on first use. */
export async function ensureIdentity(): Promise<string> {
  return storedToken() ?? fetchIdentity();
}

/**
 * Once per page load: let the backend refresh the stored token before it can
 * expire. Fire-and-forget; a failure (backend asleep, offline) is harmless,
 * because a token that has really expired is caught by the 401 path in the
 * api client.
 */
export function revalidateIdentity(): void {
  if (storedToken()) fetchIdentity().catch(() => {});
}

/** After a 401 identity_invalid: drop the dead token and get a working one. */
export async function replaceIdentity(): Promise<string> {
  clearIdentity();
  return fetchIdentity();
}
