import { act, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  decodeCompactWire,
  getAskChats,
  updateAskChat,
  getAssistJobs,
  getInsight,
  getInsightNews,
  getInsightPages,
  getInsights,
  getLateList,
  getOpsAlarms,
  getTrust,
  peekSessionFresh,
  prefetchInsights,
  suggest,
  getUpcomingMeetings,
  prefetchRouteData,
  readPath,
  setBatchTransportEnabled,
  setBundlePrincipal,
  streamInsights,
} from "./api";
import { getPaneRead, getFresh, getSessionFreshRead } from "./api-core";
import { getOpsAlarms as adminAlarms } from "./api-admin";
import { peekAskChats, prefetchAskChats } from "./api-ask";
import { setViewingAs } from "./view-as";
import { ApiError } from "./errors";
import { resetSessionCaches } from "./session-cache";
import { EARLY_READS_SCRIPT } from "./ticket-boot";
import {
  bumpSseInvalidation,
  clearKeptReads,
  forgetKeptReads,
  readAhead,
  setSseHealthy,
  useRead,
} from "./use-read";

describe("Wire transport optimizations", () => {
  const origFetch = globalThis.fetch;

  afterEach(() => {
    setViewingAs(null);
    globalThis.fetch = origFetch;
    setBatchTransportEnabled(null);
    setSseHealthy(false);
    resetSessionCaches();
    forgetKeptReads();
    setBundlePrincipal(null);
    window.sessionStorage.clear();
  });

  it("eliminates the 6x 503 /api/insights/{id} storm on cold load, return, and reload", async () => {
    setBundlePrincipal("alice");
    const calls: string[] = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      calls.push(path);
      return new Response(
        JSON.stringify({ error: { code: "not_served", message: "Insights not served in mock mode" } }),
        { status: 503, headers: { "Content-Type": "application/json" } },
      );
    });
    globalThis.fetch = fetchMock as typeof fetch;

    // Simulate Cold Home React commit: child effects call getInsight(id) right before Desk calls getInsights()
    const ids = [
      "measure_revenue",
      "measure_gross_margin",
      "measure_orders_booked",
      "measure_receivables_overdue_net",
      "receivables_to_chase",
      "customers_waiting",
    ];
    const tilePromises = ids.map((id) => getInsight(id).catch((e) => e));
    const listPromise = getInsights().catch((e) => e);

    const [listErr, ...tileErrs] = await Promise.all([listPromise, ...tilePromises]);
    expect(listErr).toBeInstanceOf(ApiError);
    expect((listErr as ApiError).status).toBe(503);
    expect((listErr as ApiError).code).toBe("not_served");
    for (const err of tileErrs) {
      expect(err).toBeInstanceOf(ApiError);
      expect((err as ApiError).status).toBe(503);
      expect((err as ApiError).code).toBe("not_served");
    }
    // Only /api/insights hit the wire; ZERO /api/insights/{id} requests were sent!
    expect(calls).toEqual(["/api/insights"]);

    // Return Home / retry / prefetch / streamInsights all short-circuit with 0 wire calls
    await expect(getInsights()).rejects.toMatchObject({ status: 503, code: "not_served" });
    await expect(getInsight("measure_revenue")).rejects.toMatchObject({ status: 503, code: "not_served" });
    await expect(streamInsights(() => undefined)).rejects.toMatchObject({ status: 503, code: "not_served" });
    prefetchRouteData("/insights");
    await new Promise((r) => setTimeout(r, 10));
    expect(calls).toEqual(["/api/insights"]);

    // Session reset clears the circuit breaker so a new session can query again
    resetSessionCaches();
    await expect(getInsights()).rejects.toMatchObject({ status: 503, code: "not_served" });
    expect(calls).toEqual(["/api/insights", "/api/insights"]);
  });

  it("serves warm useRead revisits with zero wire round-trips when SSE is healthy, and revalidates on retry, write, or SSE invalidation", async () => {
    let n = 0;
    const load = vi.fn(async () => `v${++n}`);
    let retryFn: (() => void) | null = null;
    function Screen() {
      const { data, at, retry } = useRead<string>("/api/team", load);
      retryFn = retry;
      return <p>{data ? `${data}:${at === null ? "fresh" : "stale"}` : "loading"}</p>;
    }

    setSseHealthy(true);
    const first = render(<Screen />);
    expect(await screen.findByText("v1:fresh")).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(1);
    first.unmount();

    // Warm tab revisit while SSE is healthy -> 0 network calls, frame-0 fresh paint
    const second = render(<Screen />);
    expect(screen.getByText("v1:fresh")).toBeInTheDocument();
    await act(async () => undefined);
    expect(load).toHaveBeenCalledTimes(1);

    // Explicit retry still hits the network
    act(() => retryFn?.());
    expect(await screen.findByText("v2:fresh")).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(2);
    second.unmount();

    // SSE invalidation (cycle/mine/door) forces revalidation on next revisit
    bumpSseInvalidation();
    const third = render(<Screen />);
    expect(await screen.findByText("v3:fresh")).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(3);
    third.unmount();

    // Own write clears kept reads and forces fresh load
    clearKeptReads();
    const fourth = render(<Screen />);
    expect(await screen.findByText("v4:fresh")).toBeInTheDocument();
    expect(load).toHaveBeenCalledTimes(4);
    fourth.unmount();
  });

  it("caches /api/schedule/overview via readPath and avoids redundant getAskChats revalidation while SSE is healthy", async () => {
    setBundlePrincipal("alice");
    const calls: string[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      calls.push(path);
      if (path.startsWith("/api/schedule/overview")) {
        return new Response(JSON.stringify({ items: [{ id: "s1" }] }), { status: 200 });
      }
      return new Response(JSON.stringify({ available: true, chats: [{ conversation_id: "c1" }] }), { status: 200 });
    }) as typeof fetch;

    const s1 = await readPath<{ items: { id: string }[] }>("/api/schedule/overview?limit=1");
    const s2 = await readPath<{ items: { id: string }[] }>("/api/schedule/overview?limit=1");
    expect(s1).toEqual(s2);
    expect(calls.filter((c) => c.startsWith("/api/schedule/overview"))).toHaveLength(1);

    setSseHealthy(true);
    const c1 = await getAskChats("");
    const c2 = await getAskChats("");
    expect(c1).toEqual(c2);
    await new Promise((r) => setTimeout(r, 15));
    expect(calls.filter((c) => c === "/api/ask/chats")).toHaveLength(1);
  });

  const readers: [string, () => Promise<unknown>][] = [
    ["suggestions", () => suggest("sample", new AbortController().signal)],
    ["insight", () => getInsight("sample")],
    ["schedule", () => readPath("/api/schedule/overview?limit=1")],
    ["chats", () => getAskChats("")],
    ["pane", () => getPaneRead("/api/pane")],
    ["weekly brief", () => getFresh("/api/brief/weekly", 60_000)],
    ["meetings", () => getSessionFreshRead("/api/brief/meetings", 60_000)],
  ];
  it.each(readers)("keeps post-event %s reads separate from older in-flight requests", async (_, read) => {
    setBundlePrincipal("alice");
    setSseHealthy(true);
    let release!: () => void;
    const pending = new Promise<void>((resolve) => { release = resolve; });
    let calls = 0;
    globalThis.fetch = vi.fn(async () => {
      const generation = ++calls;
      if (generation === 1) await pending;
      return Response.json({ generation });
    });
    const first = read();
    await vi.waitFor(() => expect(calls).toBe(1));
    bumpSseInvalidation();
    try {
      expect(await read()).toEqual({ generation: 2 });
    } finally {
      release();
    }
    await first;
    expect(await read()).toEqual({ generation: 2 });
    expect(calls).toBe(2);
  });

  it("keeps delayed admin and Home status replies out of session storage", async () => {
    setBundlePrincipal("alice");
    globalThis.fetch = vi.fn(async () => Response.json({ old: true }));
    for (const [path, read] of [
      ["/api/ops/status", adminAlarms],
      ["/api/ops/status", getOpsAlarms],
      ["/api/trust", getTrust],
    ] as const) {
      const pending = read();
      bumpSseInvalidation();
      await pending;
      expect(peekSessionFresh(path)).toBeUndefined();
      await read();
      expect(peekSessionFresh(path)).toEqual({ old: true });
    }
  });

  it("ignores a superseded Insights stream when replaying and seeding tiles", async () => {
    setBundlePrincipal("alice");
    setSseHealthy(true);
    let release!: () => void;
    const gate = new Promise<void>((done) => { release = done; });
    let calls = 0;
    globalThis.fetch = vi.fn(async () => {
      const generation = ++calls;
      if (generation === 1) await gate;
      return new Response(`{"list":{"items":[]}}\n{"id":"sample","result":{"generation":${generation}}}\n`);
    });
    const first = prefetchInsights();
    await vi.waitFor(() => expect(calls).toBe(1));
    bumpSseInvalidation();
    const seen: unknown[] = [];
    try {
      await streamInsights((line) => seen.push(line));
    } finally {
      release();
    }
    await first;
    expect(seen).toEqual([{ list: { items: [] } }, { id: "sample", result: { generation: 2 } }]);
    expect(await getInsight("sample")).toEqual({ generation: 2 });
    const replay: unknown[] = [];
    await streamInsights((line) => replay.push(line));
    expect(replay).toEqual(seen);
    expect(calls).toBe(2);
  });

  it("does not restore an obsolete Insights 503 after an event", async () => {
    setBundlePrincipal("alice");
    let calls = 0;
    globalThis.fetch = vi.fn(async () => ++calls === 1
      ? Response.json({ error: { code: "insights_not_served" } }, { status: 503 })
      : Response.json({ items: [] }));
    const pending = getInsights();
    bumpSseInvalidation();
    await expect(pending).rejects.toMatchObject({ status: 503 });
    expect(await getInsights()).toEqual({ items: [] });
  });

  it("keeps a renamed chat when an older prefetch completes last", async () => {
    setBundlePrincipal("alice");
    let release!: () => void;
    const gate = new Promise<void>((done) => { release = done; });
    const old = { available: true, chats: [{ title: "before" }] };
    const renamed = { available: true, chats: [{ title: "after" }] };
    globalThis.fetch = vi.fn(async (_, init?: RequestInit) => {
      if (init?.method === "POST") return Response.json(renamed);
      await gate;
      return Response.json(old);
    });
    const pending = prefetchAskChats();
    try {
      expect(await updateAskChat("sample", { name: "after" })).toEqual(renamed);
    } finally {
      release();
    }
    await pending;
    expect(peekAskChats()).toEqual(renamed);
    expect(peekSessionFresh("/api/ask/chats")).toEqual(renamed);
  });

  it("drops persisted chats before a mutation and separates pending reads from later ones", async () => {
    setBundlePrincipal("alice");
    let release!: () => void;
    const gate = new Promise<void>((done) => { release = done; });
    let calls = 0;
    globalThis.fetch = vi.fn(async (_, init?: RequestInit) => {
      if (init?.method === "POST") {
        await gate;
        return Response.json({ generation: 3 });
      }
      return Response.json({ generation: ++calls });
    });
    expect(await getAskChats()).toEqual({ generation: 1 });
    const pending = updateAskChat("sample", { deleted: true });
    try {
      expect(peekAskChats()).toBeUndefined();
      expect(peekSessionFresh("/api/ask/chats")).toBeUndefined();
      expect(await getAskChats()).toEqual({ generation: 2 });
    } finally {
      release();
    }
    await pending;
    expect(peekAskChats()).toEqual({ generation: 3 });
    expect(peekSessionFresh("/api/ask/chats")).toEqual({ generation: 3 });
  });

  it("discards a pre-event Ask prefetch even if it completes before the next read", async () => {
    setBundlePrincipal("alice");
    let calls = 0;
    globalThis.fetch = vi.fn(async () => Response.json({ generation: ++calls }));
    const pending = prefetchAskChats();
    bumpSseInvalidation();
    await pending;
    expect(await getAskChats()).toEqual({ generation: 2 });
  });

  it("revalidates both pending and completed hover reads after an event", async () => {
    function Page({ path }: { path: string }) {
      const { data } = useRead(path, async () => "new");
      return <p>{data}</p>;
    }
    readAhead("/api/done", async () => "old");
    await act(async () => undefined);
    readAhead("/api/pending", async () => "old");
    bumpSseInvalidation();
    await act(async () => undefined);
    render(<><Page path="/api/done" /><Page path="/api/pending" /></>);
    expect(await screen.findAllByText("new")).toHaveLength(2);
  });

  it("preserves hover priority for batched briefs and sends view-as requests directly", async () => {
    setBatchTransportEnabled(true);
    const calls: { url: string; headers: Headers }[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, headers: new Headers(init?.headers) });
      const paths = new URL(url, "http://test").searchParams.getAll("p");
      return Response.json({ items: paths.map((path) => ({ path, status: 200, body: {} })) });
    });
    const paths = ["/api/brief/weekly", "/api/brief/meetings"];
    const read = () => Promise.all(paths.map((path) => readPath(path, undefined, true)));
    await read();
    expect(calls).toHaveLength(1);
    expect(calls[0].url).toMatch(/^\/api\/batch\?/);
    expect(calls[0].headers.get("X-PLX-Ahead")).toBe("1");
    const key = "0123456789abcdef0123";
    setViewingAs({ key, name: "Test" });
    await read();
    expect(calls.slice(1).map((c) => c.url)).toEqual(paths);
    for (const { headers } of calls.slice(1)) {
      expect(headers.get("X-PLX-View-As")).toBe(key);
      expect(headers.get("X-PLX-Ahead")).toBe("1");
    }
  });

  it("decodes X-PLX-Wire: 1 shape-table payloads (~, ~r, ~~) losslessly across readPath and EARLY_READS_SCRIPT", async () => {
    const compact = {
      $w: 1,
      $k: [
        ["items", "meta", "escaped"],
        ["id", "title", "note"],
        ["count"],
      ],
      $d: [
        "~",
        0,
        [
          "~r",
          1,
          ["po-1", "Late order", null],
          ["po-2", "Pending approval", "urgent"],
        ],
        ["~", 2, 2],
        ["~~", "~", "literal"],
      ],
    };
    const expected = {
      items: [
        { id: "po-1", title: "Late order", note: null },
        { id: "po-2", title: "Pending approval", note: "urgent" },
      ],
      meta: { count: 2 },
      escaped: ["~", "literal"],
    };
    expect(decodeCompactWire(compact)).toEqual(expected);
    expect(decodeCompactWire({ plain: true })).toEqual({ plain: true });

    const seenWireHeaders: (string | undefined)[] = [];
    const fetchMock = vi.fn(async (_u: RequestInfo | URL, init?: RequestInit) => {
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      seenWireHeaders.push(hdrs["X-PLX-Wire"]);
      if (hdrs["If-None-Match"] === 'W/"w1-abc123"') {
        return new Response(null, { status: 304, headers: { ETag: 'W/"w1-abc123"' } });
      }
      return new Response(JSON.stringify(compact), {
        status: 200,
        headers: {
          "Content-Type": "application/json",
          "X-PLX-Wire": "1",
          ETag: 'W/"w1-abc123"',
        },
      });
    });
    globalThis.fetch = fetchMock as typeof fetch;

    const first = await readPath<typeof expected>("/api/test-wire");
    expect(first).toEqual(expected);
    expect(seenWireHeaders[0]).toBe("1");
    // Conditional 304 sends X-PLX-Wire: 1 + matching w1 ETag and returns the already-decoded object cleanly
    const second = await readPath<typeof expected>("/api/test-wire");
    expect(second).toEqual(expected);
    expect(seenWireHeaders[1]).toBe("1");
    expect(fetchMock).toHaveBeenCalledTimes(2);

    // EARLY_READS_SCRIPT also negotiates X-PLX-Wire: 1 and decodes seamlessly when consumed by readPath
    setBundlePrincipal("alice");
    window.history.replaceState(null, "", "/help");
    new Function(EARLY_READS_SCRIPT)();
    const earlySidebar = await readPath<typeof expected>("/api/sidebar");
    expect(earlySidebar).toEqual(expected);
  });

  it("keeps EARLY_READS_SCRIPT compact to minimize SSR HTML bytes", () => {
    expect(EARLY_READS_SCRIPT.length).toBeLessThan(2200);
  });

  it("trips insights circuit-breaker on 503 insights_not_served across getInsights, getInsight, getInsightNews, getInsightPages, and streamInsights", async () => {
    setBundlePrincipal("alice");
    const calls: string[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input);
      calls.push(path);
      return new Response(
        JSON.stringify({ error: { code: "insights_not_served", message: "Insights aren't served here." } }),
        { status: 503, headers: { "Content-Type": "application/json" } },
      );
    }) as typeof fetch;

    const tilePromises = ["measure_revenue", "measure_gross_margin"].map((id) => getInsight(id).catch((e) => e));
    const newsPromise = getInsightNews().catch((e) => e);
    const listPromise = getInsights().catch((e) => e);

    const [listErr, newsErr, ...tileErrs] = await Promise.all([listPromise, newsPromise, ...tilePromises]);
    for (const err of [listErr, newsErr, ...tileErrs]) {
      expect(err).toBeInstanceOf(ApiError);
      expect((err as ApiError).status).toBe(503);
      expect((err as ApiError).code).toBe("insights_not_served");
    }
    expect(calls).toEqual(["/api/insights"]);

    // Subsequent Return Home / /insights calls all short-circuit with 0 wire calls
    await expect(getInsightNews()).rejects.toMatchObject({ status: 503, code: "insights_not_served" });
    await expect(getInsightPages()).rejects.toMatchObject({ status: 503, code: "insights_not_served" });
    await expect(streamInsights(() => undefined)).rejects.toMatchObject({ status: 503, code: "insights_not_served" });
    expect(calls).toEqual(["/api/insights"]);
  });

  it("decodes X-PLX-Wire: 1 payloads with $s string interning (~s) and escaped literal ~s arrays", () => {
    const url = "https://contoso.sharepoint.com/sites/operations/shared";
    const compact = {
      $w: 1,
      $k: [["id", "url", "literal"]],
      $s: [url],
      $d: [
        "~r",
        0,
        ["1", ["~s", 0], ["~~", "~s", 0]],
        ["2", ["~s", 0], [["~s", 0], "plain"]],
      ],
    };
    expect(decodeCompactWire(compact)).toEqual([
      { id: "1", url, literal: ["~s", 0] },
      { id: "2", url, literal: [url, "plain"] },
    ]);
  });

  it("coalesces concurrent Home secondary reads into one GET /api/batch with X-PLX-Wire: 1, X-PLX-Batch-ETags 304s, and 404 fallback", async () => {
    setBatchTransportEnabled(true);
    setBundlePrincipal("alice");
    const calls: { url: string; headers: Record<string, string> }[] = [];

    globalThis.fetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const hdrs = (init?.headers ?? {}) as Record<string, string>;
      calls.push({ url, headers: hdrs });
      if (url.startsWith("/api/batch?")) {
        const parsed = new URL(url, "http://testserver");
        const paths = parsed.searchParams.getAll("p");
        const etags = hdrs["X-PLX-Batch-ETags"] ? (JSON.parse(hdrs["X-PLX-Batch-ETags"]) as Record<string, string>) : {};
        const items = paths.map((p) => {
          if (p === "/api/insights") {
            return { path: p, status: 503, body: { error: { code: "insights_not_served", message: "Insights aren't served here." } } };
          }
          const tag = `W/"etag-${p}"`;
          if (etags[p] === tag) {
            return { path: p, status: 304, etag: tag };
          }
          return { path: p, status: 200, etag: tag, body: { ok: true, from: p, items: [], jobs: [], meetings: [] } };
        });
        // Return in X-PLX-Wire: 1 format with $s string interning
        const env = {
          $w: 1,
          $k: [],
          $s: ["Insights aren't served here."],
          $d: { items },
        };
        return new Response(JSON.stringify(env), {
          status: 200,
          headers: { "Content-Type": "application/json", "X-PLX-Wire": "1" },
        });
      }
      return new Response(JSON.stringify({ direct: url }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch;

    // Fire 5 Home secondary reads + getInsightNews in the same tick -> 1 single GET /api/batch!
    const [meetings, jobs, late, sched, insErr, newsErr] = await Promise.all([
      getUpcomingMeetings(),
      getAssistJobs(),
      getLateList(0, undefined, 8),
      readPath<{ from: string }>("/api/schedule/overview?limit=1"),
      getInsights().catch((e) => e),
      getInsightNews().catch((e) => e),
    ]);

    expect(calls).toHaveLength(1);
    expect(calls[0].url.startsWith("/api/batch?")).toBe(true);
    expect(calls[0].headers["X-PLX-Wire"]).toBe("1");
    expect((meetings as unknown as { from: string }).from).toBe("/api/brief/meetings");
    expect((jobs as unknown as { from: string }).from).toBe("/api/assist/jobs");
    expect((late as unknown as { from: string }).from).toBe("/api/late?offset=0&limit=8");
    expect(sched.from).toBe("/api/schedule/overview?limit=1");
    expect(insErr).toBeInstanceOf(ApiError);
    expect((insErr as ApiError).code).toBe("insights_not_served");
    expect(newsErr).toBeInstanceOf(ApiError);
    expect((newsErr as ApiError).code).toBe("insights_not_served");

    // Second batch of two reads sends X-PLX-Batch-ETags and resolves 304 cleanly from cache
    const [r1, r2] = await Promise.all([
      readPath<{ from: string }>("/api/brief/meetings"),
      readPath<{ from: string }>("/api/assist/jobs"),
    ]);
    expect(calls).toHaveLength(2);
    expect(calls[1].url.startsWith("/api/batch?")).toBe(true);
    expect(JSON.parse(calls[1].headers["X-PLX-Batch-ETags"])).toEqual({
      "/api/brief/meetings": 'W/"etag-/api/brief/meetings"',
      "/api/assist/jobs": 'W/"etag-/api/assist/jobs"',
    });
    expect(r1.from).toBe("/api/brief/meetings");
    expect(r2.from).toBe("/api/assist/jobs");

    // Single request bypasses /api/batch completely
    const single = await readPath<{ direct: string }>("/api/solo-check");
    expect(single.direct).toBe("/api/solo-check");
    expect(calls[2].url).toBe("/api/solo-check");

    // Graceful fallback when /api/batch returns 404
    const fallbackCalls: string[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      fallbackCalls.push(url);
      if (url.startsWith("/api/batch?")) {
        return new Response(JSON.stringify({ error: { code: "not_found" } }), { status: 404 });
      }
      return new Response(JSON.stringify({ fallback: url }), { status: 200 });
    }) as typeof fetch;

    const [f1, f2] = await Promise.all([
      readPath<{ fallback: string }>("/api/fb-a"),
      readPath<{ fallback: string }>("/api/fb-b"),
    ]);
    expect(f1.fallback).toBe("/api/fb-a");
    expect(f2.fallback).toBe("/api/fb-b");
    expect(fallbackCalls[0].startsWith("/api/batch?")).toBe(true);
    expect(fallbackCalls.slice(1)).toEqual(["/api/fb-a", "/api/fb-b"]);
  });

  it("requests /api/brief/meetings?summary=1 when getUpcomingMeetings is called in Home summary mode", async () => {
    const requested: string[] = [];
    globalThis.fetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      requested.push(url);
      return new Response(JSON.stringify({ meetings: [], calendar_status: "connected" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    }) as typeof fetch;

    const res = await getUpcomingMeetings(undefined, true);
    expect(res.meetings).toEqual([]);
    expect(requested).toEqual(["/api/brief/meetings?summary=1"]);
  });
});
