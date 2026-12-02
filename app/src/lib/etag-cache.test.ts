import { afterEach, describe, expect, it, vi } from "vitest";
import { askOptionality, getHomeNeeds, getSidebar, markBriefingSeen, prefetchRouteData, readPath, setBundlePrincipal, setHomeItemState, streamInsights, type InsightsLine } from "./api";
import { resetSessionCaches } from "./session-cache";
import { EARLY_READS_SCRIPT } from "./ticket-boot";

describe("Client ETag / If-None-Match 304 caching and askOptionality reuse", () => {
  const origFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = origFetch;
    resetSessionCaches();
    window.sessionStorage.clear();
  });

  it("sends If-None-Match on repeat GET and returns cached object on 304 Not Modified", async () => {
    const payload = { decisions: 4, late: 2 };
    const fetchMock = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (hdrs["If-None-Match"] === 'W/"abc123"') {
        return new Response(null, { status: 304, headers: { ETag: 'W/"abc123"' } });
      }
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json", ETag: 'W/"abc123"' },
      });
    });
    globalThis.fetch = fetchMock as typeof fetch;

    const first = await readPath<typeof payload>("/api/sidebar");
    expect(first).toEqual(payload);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    const second = await readPath<typeof payload>("/api/sidebar");
    expect(second).toEqual(payload);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    const secondHeaders = (fetchMock.mock.calls[1][1]?.headers ?? {}) as Record<string, string>;
    expect(secondHeaders["If-None-Match"]).toBe('W/"abc123"');

    // Session reset must purge cached ETags so the next reader sends a clean GET
    resetSessionCaches();
    await readPath<typeof payload>("/api/sidebar");
    const thirdHeaders = (fetchMock.mock.calls[2][1]?.headers ?? {}) as Record<string, string>;
    expect(thirdHeaders["If-None-Match"]).toBeUndefined();
  });

  it("handles 304 responses with a non-null ReadableStream body (real Chromium behavior)", async () => {
    const payload = { items: [{ id: "m1", title: "Standup" }] };
    const fetchMock = vi.fn(async (_url: RequestInfo | URL, init?: RequestInit) => {
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (hdrs["If-None-Match"] === 'W/"stream304"') {
        const emptyStream = new ReadableStream<Uint8Array>({ start(c) { c.close(); } });
        return {
          status: 304,
          statusText: "Not Modified",
          ok: false,
          headers: new Headers({ ETag: 'W/"stream304"' }),
          body: emptyStream,
        } as unknown as Response;
      }
      return new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json", ETag: 'W/"stream304"' },
      });
    });
    globalThis.fetch = fetchMock as typeof fetch;

    const first = await readPath<typeof payload>("/api/brief/meetings");
    expect(first).toEqual(payload);

    // Must not call `new Response(stream, { status: 304 })` (which throws TypeError in Chromium)
    const second = await readPath<typeof payload>("/api/brief/meetings");
    expect(second).toEqual(payload);
  });

  it("caches /api/ask/optionality across repeat visits in the same session", async () => {
    const catalog = { modes: [], commands: [], skills: [], sources: [], formats: [], departments: [] };
    const fetchMock = vi.fn(async () =>
      new Response(JSON.stringify(catalog), {
        status: 200,
        headers: { "Content-Type": "application/json", ETag: 'W/"opt1"' },
      }),
    );
    globalThis.fetch = fetchMock as typeof fetch;

    const a = await askOptionality();
    const b = await askOptionality();
    expect(a).toEqual(catalog);
    expect(b).toEqual(catalog);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("EARLY_READS_SCRIPT captures ETags for 304 revalidation and reuses cached bodies on 304 reload", async () => {
    setBundlePrincipal("alice");
    const sidebar = { late: 2, home_decisions: 3, assist_ready: 1 };
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (path === "/api/sidebar") {
        if (hdrs["If-None-Match"] === 'W/"sb-1"') {
          return new Response(null, { status: 304, headers: { ETag: 'W/"sb-1"' } });
        }
        return new Response(JSON.stringify(sidebar), {
          status: 200,
          headers: { "Content-Type": "application/json", ETag: 'W/"sb-1"' },
        });
      }
      return new Response(JSON.stringify({ mode: "dev", principal: "alice" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    globalThis.fetch = fetchMock as typeof fetch;

    window.history.replaceState(null, "", "/help");
    new Function(EARLY_READS_SCRIPT)();

    // Consume early /api/sidebar -> populates etagCache & sessionStorage ETag
    const first = await readPath<typeof sidebar>("/api/sidebar");
    expect(first).toEqual(sidebar);

    // Subsequent direct read sends If-None-Match from the early read's ETag -> 304 Not Modified
    const second = await readPath<typeof sidebar>("/api/sidebar");
    expect(second).toEqual(sidebar);
    const sidebarCalls = fetchMock.mock.calls.filter(([u]) => String(u) === "/api/sidebar");
    expect(sidebarCalls).toHaveLength(2);
    expect(((sidebarCalls[1][1]?.headers ?? {}) as Record<string, string>)["If-None-Match"]).toBe('W/"sb-1"');

    // Reload: EARLY_READS_SCRIPT sends If-None-Match from sessionStorage and resolves 304 cleanly
    new Function(EARLY_READS_SCRIPT)();
    const third = await readPath<typeof sidebar>("/api/sidebar");
    expect(third).toEqual(sidebar);
    const allSidebarCalls = fetchMock.mock.calls.filter(([u]) => String(u) === "/api/sidebar");
    expect(allSidebarCalls).toHaveLength(3);
    expect(((allSidebarCalls[2][1]?.headers ?? {}) as Record<string, string>)["If-None-Match"]).toBe('W/"sb-1"');
    setBundlePrincipal(null);
  });

  it("preserves freshReads on non-mutating writes and preserves ETags across mutating writes", async () => {
    setBundlePrincipal("alice");
    let homeVersion = 1;
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      if (method !== "GET") {
        if (path === "/api/home/item-state") homeVersion = 2;
        return new Response(JSON.stringify({ ok: true, item_id: "i1", state: "closed" }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (path === "/api/sidebar") {
        if (hdrs["If-None-Match"] === 'W/"sb-keep"') {
          return new Response(null, { status: 304, headers: { ETag: 'W/"sb-keep"' } });
        }
        return new Response(JSON.stringify({ late: 1 }), {
          status: 200,
          headers: { "Content-Type": "application/json", ETag: 'W/"sb-keep"' },
        });
      }
      if (path === "/api/home/needs") {
        const tag = `W/"hn-${homeVersion}"`;
        if (hdrs["If-None-Match"] === tag) {
          return new Response(null, { status: 304, headers: { ETag: tag } });
        }
        return new Response(JSON.stringify({ items: [{ id: `v${homeVersion}` }] }), {
          status: 200,
          headers: { "Content-Type": "application/json", ETag: tag },
        });
      }
      return new Response("{}", { status: 200 });
    });
    globalThis.fetch = fetchMock as typeof fetch;

    await getSidebar();
    await getHomeNeeds();

    // Non-mutating write (/api/briefing/seen) keeps freshReads intact -> 0 extra GETs
    await markBriefingSeen();
    await getSidebar();
    await getHomeNeeds();
    expect(fetchMock.mock.calls.filter(([u]) => String(u) === "/api/sidebar")).toHaveLength(1);
    expect(fetchMock.mock.calls.filter(([u]) => String(u) === "/api/home/needs")).toHaveLength(1);

    // Mutating write (/api/home/item-state) clears freshReads, but keeps ETags so:
    // - unchanged /api/sidebar returns 304 (If-None-Match sent!)
    // - changed /api/home/needs gets fresh v2 body (If-None-Match sent, server returns 200!)
    await setHomeItemState("i1", "closed");
    const sbAfter = await getSidebar();
    const hnAfter = await getHomeNeeds();
    expect(sbAfter).toEqual({ late: 1 });
    expect((hnAfter as unknown as { items: { id: string }[] }).items[0].id).toBe("v2");
    const sbCalls = fetchMock.mock.calls.filter(([u]) => String(u) === "/api/sidebar");
    expect(sbCalls).toHaveLength(2);
    expect(((sbCalls[1][1]?.headers ?? {}) as Record<string, string>)["If-None-Match"]).toBe('W/"sb-keep"');
    setBundlePrincipal(null);
  });

  it("prefetchInsights caches stream lines within TTL and streamInsights bypasses cache on force=true", async () => {
    const { prefetchInsights } = await import("./api");
    const ndjson = [
      JSON.stringify({ list: { scope: "self", items: [], measures: [] } }),
      JSON.stringify({ id: "m1", result: { id: "m1", rows: [] } }),
    ].join("\n") + "\n";
    const fetchMock = vi.fn(async () => new Response(ndjson, { status: 200 }));
    globalThis.fetch = fetchMock as typeof fetch;

    await prefetchInsights();
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Opening /insights right after prefetch reuses cached lines with 0 wire bytes
    const second: InsightsLine[] = [];
    await streamInsights((l) => second.push(l));
    expect(second).toHaveLength(2);
    expect(fetchMock).toHaveBeenCalledTimes(1);

    // Explicit refresh (force=true) hits the network
    const third: InsightsLine[] = [];
    await streamInsights((l) => third.push(l), undefined, undefined, true);
    expect(third).toHaveLength(2);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("prefetchRouteData avoids heavy speculative endpoints (/api/home, /api/home/needs, /api/ops/status, /api/insights/all/stream) on hover", async () => {
    const seen: string[] = [];
    globalThis.fetch = vi.fn(async (url: RequestInfo | URL) => {
      seen.push(String(url));
      return new Response(JSON.stringify({ items: [], chats: [] }), { status: 200 });
    }) as typeof fetch;

    for (const route of ["/", "/ops", "/team", "/data-health", "/insights"]) {
      prefetchRouteData(route);
    }
    await new Promise((r) => setTimeout(r, 20));
    expect(seen).toContain("/api/insights");
    expect(seen).not.toContain("/api/home");
    expect(seen).not.toContain("/api/home/needs");
    expect(seen).not.toContain("/api/ops/status");
    expect(seen).not.toContain("/api/team");
    expect(seen).not.toContain("/api/trust");
    expect(seen.some((u) => u.includes("/api/insights/all/stream"))).toBe(false);
  });
});
