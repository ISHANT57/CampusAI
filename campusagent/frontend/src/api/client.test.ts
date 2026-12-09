import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { api } from "./client";
import { storedToken } from "./identity";

const KEY = "campusagent.identity";

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
}

describe("identity refresh on 401 (P1-8)", () => {
  let fetchMock: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    localStorage.clear();
    fetchMock = vi.fn();
    vi.stubGlobal("fetch", fetchMock);
  });
  afterEach(() => vi.unstubAllGlobals());

  it("replaces a dead token and retries the request once", async () => {
    localStorage.setItem(KEY, "stale.1.sig");
    fetchMock
      .mockResolvedValueOnce(json(401, { detail: { message: "expired", reason: "identity_invalid" } }))
      .mockResolvedValueOnce(json(200, { token: "fresh.2.sig" }))
      .mockResolvedValueOnce(json(200, { runs: [], total: 0 }));

    await expect(api.listRuns()).resolves.toEqual({ runs: [], total: 0 });

    const headerOf = (i: number) => new Headers(fetchMock.mock.calls[i][1].headers).get("X-Identity");
    expect(headerOf(0)).toBe("stale.1.sig");
    expect(String(fetchMock.mock.calls[1][0])).toContain("/api/v1/identity");
    expect(headerOf(2)).toBe("fresh.2.sig");
    expect(storedToken()).toBe("fresh.2.sig");
  });

  it("does not loop when the retry is refused too", async () => {
    localStorage.setItem(KEY, "stale.1.sig");
    const refused = () => json(401, { detail: { message: "expired", reason: "identity_invalid" } });
    fetchMock
      .mockResolvedValueOnce(refused())
      .mockResolvedValueOnce(json(200, { token: "fresh.2.sig" }))
      .mockResolvedValueOnce(refused());

    await expect(api.listRuns()).rejects.toMatchObject({ status: 401, reason: "identity_invalid" });
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("other 401s are not treated as an identity problem", async () => {
    localStorage.setItem(KEY, "good.1.sig");
    fetchMock.mockResolvedValueOnce(json(401, { detail: "nope" }));
    await expect(api.listRuns()).rejects.toMatchObject({ status: 401 });
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(storedToken()).toBe("good.1.sig");
  });
});
