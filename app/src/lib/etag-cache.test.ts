import { afterEach, describe, expect, it, vi } from "vitest";
import { askOptionality, readPath } from "./api";
import { resetSessionCaches } from "./session-cache";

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
});
