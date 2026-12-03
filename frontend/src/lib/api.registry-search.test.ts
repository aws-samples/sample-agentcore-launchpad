import { afterEach, describe, expect, it, vi } from "vitest";

import { api } from "./api";

afterEach(() => vi.unstubAllGlobals());

function response() {
  const body = { records: [], search_type: "HYBRID", requested_search_type: "HYBRID", truncated: false };
  const fetch = vi.fn<typeof globalThis.fetch>(async () => new Response(JSON.stringify(body), { status: 200 }));
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

function url(fetch: ReturnType<typeof response>, i: number) {
  return new URL(fetch.mock.calls[i][0] as string, "http://localhost");
}

describe("Registry search client contract", () => {
  it("sends only the query by default (the server ranks HYBRID)", async () => {
    const fetch = response();
    const out = await api.registrySearch("who handles refunds?");
    const u = url(fetch, 0);
    expect(u.pathname).toBe("/api/registry/records/search");
    expect(u.searchParams.get("q")).toBe("who handles refunds?");
    expect(u.searchParams.has("search_type")).toBe(false);
    expect(u.searchParams.has("type")).toBe(false);
    expect(out.search_type).toBe("HYBRID");
  });

  it("passes the ranking and the record type", async () => {
    const fetch = response();
    await api.registrySearch("hr & leave", { searchType: "KEYWORD", type: "A2A" });
    const u = url(fetch, 0);
    expect(u.searchParams.get("q")).toBe("hr & leave");
    expect(u.searchParams.get("search_type")).toBe("KEYWORD");
    expect(u.searchParams.get("type")).toBe("A2A");
  });
});
