import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { prefetchSource, beginAuthCheck, setBundlePrincipal, settleAuth, ask, ASK_STALL_MS, getApprovals, onHomeBundleFresh, startHomeBundle, IDLE_STALL_MS, getHomeNeeds, getLateList, getMe, getOpsAlarms, getObject, getRecordViews, getSharePointFolders, getSuggestions, getTeamPerson, getWeeklyReview, askPanel, peekPane, peekSessionFresh, prefetchFriendlyRecord, prefetchRecord, prefetchRouteData, suggest, streamInsights, getInsight, saveInsight, logout, getObjectSection, getSource, bizPage, bizPagePath, mergeSection, READING_MOST_MS, READING_POLL_MS, readingDelay, setTokenProvider, PANE_REUSE_MS, onUnauthorized } from "./api";
import { ApiError } from "./errors";
import { resetSessionCaches } from "./session-cache";
import type { AskEvent, ObjectPage, ObjectSection } from "./types";

function streamResponse(chunks: string[], status = 200): Response {
  const enc = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(c) {
      chunks.forEach((s) => c.enqueue(enc.encode(s)));
      c.close();
    },
  });
  return new Response(body, { status, headers: { "Content-Type": "text/event-stream" } });
}

async function collect(chunks: string[]): Promise<AskEvent[]> {
  vi.stubGlobal("fetch", vi.fn(async () => streamResponse(chunks)));
  const out: AskEvent[] = [];
  for await (const e of ask({ question: "q" })) out.push(e);
  return out;
}

afterEach(() => vi.unstubAllGlobals());

describe("ask stream", () => {
  it("yields typed events in order and stops at the answer", async () => {
    const evs = await collect([
      'event: status\ndata: {"step":"s","message":"Searching"}\n\n',
      'event: token\ndata: {"text":"Hi"}\n\n',
      'event: answer\ndata: {"answer_id":"a1","direct_answer":"Hi","facts":[],"not_found":[],"hidden":{"count":0,"by_owner":[]},"conflicts":[],"freshness":{"as_of":"2026-10-29T10:00:00Z"}}\n\n',
      'event: token\ndata: {"text":"after the answer"}\n\n',
    ]);
    expect(evs.map((e) => e.event)).toEqual(["status", "token", "answer"]);
  });

  it("drops unknown event names instead of rendering them", async () => {
    const evs = await collect([
      'event: debug\ndata: {"sql":"select *"}\n\n',
      'event: token\ndata: {"text":"x"}\n\n',
      'event: error\ndata: {"code":"timeout"}\n\n',
    ]);
    expect(evs.map((e) => e.event)).toEqual(["token", "error"]);
  });

  it("turns malformed data into a plain stream error", async () => {
    const evs = await collect(['event: token\ndata: {"text":"x"}\n\n', "event: answer\ndata: {not json\n\n"]);
    expect(evs[evs.length - 1]).toMatchObject({ event: "error", data: { code: "stream_interrupted" } });
    expect(evs.some((e) => e.event === "answer")).toBe(false);
  });

  it("reports a stream that ends without an answer as interrupted", async () => {
    const evs = await collect(['event: token\ndata: {"text":"half"}\n\n']);
    expect(evs.map((e) => e.event)).toEqual(["token", "error"]);
  });

  it("raises an ApiError with the server code on a non-2xx", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response(JSON.stringify({ error: { code: "sign_in_required", message: "Please sign in." } }), { status: 401 })),
    );
    await expect(ask({ question: "q" }).next()).rejects.toMatchObject({ status: 401, code: "sign_in_required" });
  });
});

describe("getObject", () => {
  it("fails closed on a malformed type or id without calling the API", async () => {
    const f = vi.fn();
    vi.stubGlobal("fetch", f);
    for (const t of ["../me", "Purchase Order", "", "1po", "x".repeat(61), "po/../../auth"]) {
      await expect(getObject(t, "1")).rejects.toBeInstanceOf(ApiError);
    }
    await expect(getObject("PurchaseOrder", "")).rejects.toBeInstanceOf(ApiError);
    await expect(getObject("PurchaseOrder", "x".repeat(701))).rejects.toBeInstanceOf(ApiError);
    expect(f).not.toHaveBeenCalled();
  });

  it("encodes the id so it cannot change the path", async () => {
    const f = vi.fn(async () => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", f);
    await getObject("PurchaseOrder", "../../auth/logout");
    expect((f.mock.calls[0] as unknown[])[0]).toBe("/api/object/PurchaseOrder/..%2F..%2Fauth%2Flogout");
  });
});

describe("page sections", () => {
  it("fails closed on an unknown section, type or id without calling the API, and encodes the id", async () => {
    const f = vi.fn(async () => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", f);
    await expect(getObjectSection("hidden" as never, "PurchaseOrder", "1")).rejects.toBeInstanceOf(ApiError);
    await expect(getObjectSection("people", "../me", "1")).rejects.toBeInstanceOf(ApiError);
    await expect(getObjectSection("people", "PurchaseOrder", "")).rejects.toBeInstanceOf(ApiError);
    expect(f).not.toHaveBeenCalled();
    await getObjectSection("trail", "PurchaseOrder", "../../auth/logout");
    expect((f.mock.calls[0] as unknown[])[0]).toBe("/api/object-section/trail/PurchaseOrder/..%2F..%2Fauth%2Flogout");
  });

  it("merges each section into its own record only, as the full page carries it", () => {
    const page = { object_id: "PO:1", status: { state: "open", text: "Open", sources: [] }, late_lines: [], not_found: [{ what: "Receipt" }] } as unknown as ObjectPage;
    const late = { object_id: "PO:1", section: "late", applies: true, status: { state: "late", text: "Late by 3 days", sources: [] }, late_lines: [{ line: "L1", sources: [] }] } as unknown as ObjectSection;
    const merged = mergeSection(page, late);
    expect(merged.status.state).toBe("late");
    expect(merged.late_lines).toHaveLength(1);
    // a late check that established nothing keeps the quick read's status
    expect(mergeSection(page, { ...late, status: null }).status.state).toBe("open");
    // a section of another record changes nothing
    expect(mergeSection(page, { ...late, object_id: "PO:2" })).toBe(page);
    const trail = { object_id: "PO:1", section: "trail", applies: true, late_lines: [], trail: null, not_found: [{ what: "Receipt (2 messages mention it)" }] } as unknown as ObjectSection;
    expect(mergeSection(page, trail).not_found?.[0].what).toMatch(/mention/);
    expect(mergeSection(page, { ...trail, not_found: null }).not_found).toBe(page.not_found);
    // the page's drafts come with its trail section
    const drafts = [{ id: "chase:PO:1", kind: "vendor_chase", title: "Chase", sent: false }];
    expect(mergeSection(page, { ...trail, proposals: drafts } as unknown as ObjectSection).proposals).toEqual(drafts);
    expect(mergeSection(page, trail).proposals).toBe(page.proposals);
  });
});

describe("identity on every call", () => {
  afterEach(() => setTokenProvider(null));

  it("sends the Microsoft access token as Bearer on JSON calls and the ask stream", async () => {
    const f = vi.fn(async (url: string) =>
      url === "/api/ask" ? streamResponse(['event: error\ndata: {"code":"timeout","message":""}\n\n']) : new Response("{}", { status: 200 }),
    );
    vi.stubGlobal("fetch", f);
    setTokenProvider(async () => "tok-123");
    await getSource("bc://x/1");
    for await (const _ of ask({ question: "q" })) void _;
    for (const call of f.mock.calls as unknown as [string, RequestInit][]) {
      expect((call[1].headers as Record<string, string>).Authorization).toBe("Bearer tok-123");
    }
  });

  it("sends a record's handle, chain and id whole: a cut identifier would name another record", async () => {
    const f = vi.fn(async () => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", f);
    const h = "sage://customer/" + "x".repeat(900);
    await bizPage("customer", { h, chain: "c".repeat(300) });
    await bizPage("purchase_order", { record: "PurchaseOrder:" + "y".repeat(900) });
    const urls = (f.mock.calls as unknown as [string][]).map((c) => new URL(c[0], "http://x"));
    expect(urls[0].searchParams.get("h")).toBe(h);
    expect(urls[0].searchParams.get("chain")).toHaveLength(300);
    expect(urls[1].searchParams.get("record")).toHaveLength(914);
  });

  it("sends no Authorization header in cookie (dev) mode", async () => {
    const f = vi.fn(async () => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", f);
    await getSource("bc://x/1");
    const init = (f.mock.calls[0] as unknown as [string, RequestInit])[1];
    expect((init.headers as Record<string, string>).Authorization).toBeUndefined();
    expect(init.credentials).toBe("same-origin");
  });
});

// 12-15: a single 401 signed the person out. A refused token is renewed and the request sent
// once more; only a refusal of the renewed token reaches the auth layer.
describe("a refused Microsoft token is renewed before anyone is signed out", () => {
  afterEach(() => setTokenProvider(null));
  const refused = () => new Response(JSON.stringify({ error: { code: "sign_in_required" } }), { status: 401, headers: { "Content-Type": "application/json" } });

  it("renews once and answers: the session stays", async () => {
    const out = vi.fn();
    const off = onUnauthorized(out);
    const f = vi.fn(async (_u: string, init: RequestInit) =>
      (init.headers as Record<string, string>).Authorization === "Bearer new" ? new Response("{}", { status: 200 }) : refused());
    vi.stubGlobal("fetch", f);
    const provider = vi.fn(async (o?: { rejected?: string | null }) => (o?.rejected === "old" ? "new" : "old"));
    setTokenProvider(provider);
    await getSource("bc://x/renew");
    const first = await ask({ question: "q" }).next();   // the Ask stream too
    expect(first.value).toMatchObject({ event: "error", data: { code: "stream_interrupted" } });   // 200 "{}" in this stub: sent, not refused
    expect(provider).toHaveBeenCalledWith({ rejected: "old" });
    expect(out).not.toHaveBeenCalled();
    off();
  });

  it("a renewed token refused too, or none to renew: the auth layer hears it once per request", async () => {
    const out = vi.fn();
    const off = onUnauthorized(out);
    vi.stubGlobal("fetch", vi.fn(async () => refused()));
    setTokenProvider(async (o?: { rejected?: string | null }) => (o?.rejected ? "also-refused" : "first"));
    await expect(getSource("bc://x/refused")).rejects.toMatchObject({ status: 401 });
    expect(out).toHaveBeenCalledTimes(1);
    setTokenProvider(async () => null);   // Microsoft needs the person: nothing to renew
    await expect(getSource("bc://x/none")).rejects.toMatchObject({ status: 401 });
    expect(out).toHaveBeenCalledTimes(2);
    off();
  });

  it("a read that left in the instant before the token was installed is sent again with it (reopened chat, 12-15)", async () => {
    const out = vi.fn();
    const off = onUnauthorized(out);
    const f = vi.fn(async (_u: string, init: RequestInit) => {
      if ((init.headers as Record<string, string>).Authorization === "Bearer tok") return new Response("{}", { status: 200 });
      setTokenProvider(async () => "tok");   // the sign-in check installs the token while this read is out
      return refused();
    });
    vi.stubGlobal("fetch", f);
    await expect(getSource("bc://x/early")).resolves.toBeTruthy();
    expect(f).toHaveBeenCalledTimes(2);
    // ... and when the installed token is itself refused (it ran out while the tab slept): renewed too
    const g = vi.fn(async (_u: string, init: RequestInit) => {
      const auth = (init.headers as Record<string, string>).Authorization;
      if (auth === "Bearer renewed") return new Response("{}", { status: 200 });
      if (!auth) setTokenProvider(async (o?: { rejected?: string | null }) => (o?.rejected === "stale" ? "renewed" : "stale"));
      return refused();
    });
    vi.stubGlobal("fetch", g);
    setTokenProvider(null);
    await expect(getSource("bc://x/early-stale")).resolves.toBeTruthy();
    expect(g.mock.calls.map((c) => ((c as unknown as [string, RequestInit])[1].headers as Record<string, string>).Authorization ?? null))
      .toEqual([null, "Bearer stale", "Bearer renewed"]);
    expect(out).not.toHaveBeenCalled();
    off();
  });

  it("an Ask sent while the sign-in check is choosing waits for it and goes with the token", async () => {
    const f = vi.fn(async () => streamResponse(['event: error\ndata: {"code":"timeout","message":""}\n\n']));
    vi.stubGlobal("fetch", f);
    beginAuthCheck();
    const asked = ask({ question: "q" }).next();
    await new Promise((r) => setTimeout(r, 20));
    expect(f).not.toHaveBeenCalled();
    setTokenProvider(async () => "tok-ask");
    settleAuth();
    await asked;
    expect(((f.mock.calls[0] as unknown as [string, RequestInit])[1].headers as Record<string, string>).Authorization).toBe("Bearer tok-ask");
  });

  it("Microsoft unreachable: the request fails as a plain retryable notice, nobody is signed out", async () => {
    const out = vi.fn();
    const off = onUnauthorized(out);
    const f = vi.fn(async () => new Response("{}", { status: 200 }));
    vi.stubGlobal("fetch", f);
    setTokenProvider(async () => {
      throw new ApiError(503, "sign_in_unreachable");
    });
    await expect(getSource("bc://x/offline")).rejects.toMatchObject({ status: 503, code: "sign_in_unreachable" });
    expect(f).not.toHaveBeenCalled();   // never sent without the token
    expect(out).not.toHaveBeenCalled();
    off();
  });

  it("the server's access check unavailable for a moment (503) is read again, never 'no access'", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      let n = 0;
      vi.stubGlobal("fetch", vi.fn(async () =>
        ++n === 1
          ? new Response(JSON.stringify({ error: { code: "access_check_unavailable" } }), { status: 503, headers: { "Content-Type": "application/json", "Retry-After": "2" } })
          : new Response(JSON.stringify({ ok: 1 }), { status: 200 })));
      setTokenProvider(async () => "tok");
      const got = getSource("bc://x/held");
      await vi.advanceTimersByTimeAsync(1500);
      await expect(got).resolves.toBeTruthy();
      expect(n).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });
});

describe("a read Postgres could not take for a moment", () => {
  afterEach(() => setTokenProvider(null));
  it("is read again after the Retry-After the server said, never shown as a failure", async () => {
    const sent: number[] = [];
    vi.stubGlobal("fetch", vi.fn(async () => {
      sent.push(Date.now());
      return sent.length === 1
        ? new Response(JSON.stringify({ error: { code: "busy", message: "The Workbench is busy right now." } }), { status: 503, headers: { "Content-Type": "application/json", "Retry-After": "1" } })
        : new Response(JSON.stringify({ ok: 1 }), { status: 200 });
    }));
    setTokenProvider(async () => "tok");
    await expect(getSource("bc://x/busy")).resolves.toBeTruthy();
    expect(sent).toHaveLength(2);
    expect(sent[1] - sent[0]).toBeGreaterThanOrEqual(900);
  });

  it("a busy answer with no Retry-After (a read that ran out of time) is not sent again", async () => {
    let n = 0;
    vi.stubGlobal("fetch", vi.fn(async () => {
      n += 1;
      return new Response(JSON.stringify({ error: { code: "busy", message: "busy" } }), { status: 503, headers: { "Content-Type": "application/json" } });
    }));
    setTokenProvider(async () => "tok");
    await expect(getSource("bc://x/slow")).rejects.toBeInstanceOf(ApiError);
    expect(n).toBe(1);
  });
});

describe("logout (WEB-014)", () => {
  const status = (n: number) => vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ error: { code: "x" } }), { status: n, headers: { "Content-Type": "application/json" } })));
  it("fails when the server could not end the session, and counts an already-ended one as done", async () => {
    status(500);
    await expect(logout()).rejects.toBeInstanceOf(ApiError);
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("network"); }));
    await expect(logout()).rejects.toBeInstanceOf(TypeError);
    status(401);
    await expect(logout()).resolves.toBeUndefined();
    status(200);
    await expect(logout()).resolves.toBeUndefined();
  });
});

describe("Today lists still being read", () => {
  afterEach(() => vi.useRealTimers());

  it("asks again until the page is there and never hands back the empty placeholder", async () => {
    vi.useFakeTimers();
    const answers = [
      { status: "unavailable", total: 0, items: [], reading: true },
      { status: "unavailable", total: 0, items: [], reading: true },
      { status: "read", total: 2, items: [{ id: "a" }, { id: "b" }] },
    ];
    const fetch = vi.fn(async () => new Response(JSON.stringify(answers.shift()), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const got = getSuggestions();
    await vi.advanceTimersByTimeAsync(READING_POLL_MS * 3);
    await expect(got).resolves.toMatchObject({ status: "read", total: 2 });
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it("asks again soon at first, then no more often than READING_POLL_MS (twice that on a long read)", () => {
    expect(readingDelay(0, 0)).toBeLessThan(READING_POLL_MS);
    expect(readingDelay(1, 500)).toBeGreaterThan(readingDelay(0, 0));
    expect(readingDelay(20, 5_000)).toBe(READING_POLL_MS);
    expect(readingDelay(20, 20_000)).toBe(READING_POLL_MS * 2);
    expect(readingDelay(20, 60_000)).toBe(READING_POLL_MS * 4);   // a long read: asked seldom
  });

  it("shares one request between callers of the same read, and one caller's abort leaves the other's", async () => {
    vi.useFakeTimers();
    const answers = [
      { status: "unavailable", total: 0, items: [], reading: true },
      { status: "read", total: 1, items: [{ id: "a" }] },
    ];
    const fetch = vi.fn(async () => new Response(JSON.stringify(answers.shift()), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const left = new AbortController();
    const first = getSuggestions(left.signal).catch((e) => e);
    const second = getSuggestions();
    left.abort();
    await vi.advanceTimersByTimeAsync(READING_POLL_MS * 2);
    expect((await first as DOMException).name).toBe("AbortError");
    await expect(second).resolves.toMatchObject({ status: "read", total: 1 });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("a plain read asked twice at once is one request; asked again after it answered, a new one", async () => {
    let n = 0;
    const fetch = vi.fn(async () => new Response(JSON.stringify({ n: ++n }), { status: 200 }));
    vi.stubGlobal("fetch", fetch);
    const [a, b] = await Promise.all([getOpsAlarms(), getOpsAlarms()]);
    expect(fetch).toHaveBeenCalledTimes(1);
    expect(a).toEqual({ n: 1 });
    expect(b).toEqual({ n: 1 });
    // another path is its own read; the same path after the answer is read again (never stale)
    await getMe();
    await expect(getOpsAlarms()).resolves.toEqual({ n: 3 });
    expect(fetch).toHaveBeenCalledTimes(3);
  });

  it("a plain read: one caller's abort leaves the other's answer, the last one's stops the request", async () => {
    let seen: AbortSignal | undefined;
    let answer: (r: Response) => void = () => undefined;
    const fetch = vi.fn((_url: string, init?: RequestInit) => {
      seen = init?.signal ?? undefined;
      return new Promise<Response>((done) => (answer = done));
    });
    vi.stubGlobal("fetch", fetch);
    const left = new AbortController();
    const first = getOpsAlarms(left.signal).catch((e) => e);
    const second = getOpsAlarms();
    await Promise.resolve();
    left.abort();
    expect((await first as DOMException).name).toBe("AbortError");
    expect(seen?.aborted).toBe(false);
    answer(new Response(JSON.stringify({ ok: 1 }), { status: 200 }));
    await expect(second).resolves.toEqual({ ok: 1 });
    expect(fetch).toHaveBeenCalledTimes(1);
    const gone = new AbortController();
    const third = getOpsAlarms(gone.signal).catch((e) => e);
    await Promise.resolve();
    gone.abort();
    expect((await third as DOMException).name).toBe("AbortError");
    expect(seen?.aborted).toBe(true);
  });

  it("a read under way when the person changes is never shared with the next caller", async () => {
    vi.useFakeTimers();
    const answers = [
      { status: "unavailable", total: 0, items: [], reading: true },
      { status: "read", total: 1, items: [{ id: "theirs" }] },
    ];
    const fetch = vi.fn(async (_url: string, init?: RequestInit) => {
      if (init?.signal?.aborted) throw new DOMException("aborted", "AbortError");
      return new Response(JSON.stringify(answers.shift()), { status: 200 });
    });
    vi.stubGlobal("fetch", fetch);
    const before = getSuggestions().catch((e) => e);
    await vi.advanceTimersByTimeAsync(0); // the first person's read is under way, waiting to ask again
    resetSessionCaches();
    const after = getSuggestions();
    await vi.advanceTimersByTimeAsync(READING_POLL_MS * 2);
    expect((await before as DOMException).name).toBe("AbortError");
    await expect(after).resolves.toMatchObject({ items: [{ id: "theirs" }] });
    expect(fetch).toHaveBeenCalledTimes(2);
  });

  it("still reading after the most it waits: the calm busy notice", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ total: 0, offset: 0, items: [], reading: true }), { status: 200 })));
    const got = getLateList(0).catch((e) => e);
    await vi.advanceTimersByTimeAsync(READING_MOST_MS + READING_POLL_MS * 2);
    const err = await got;
    expect(err).toBeInstanceOf(ApiError);
    expect((err as ApiError).code).toBe("busy");
  });
});

describe("a read the server never answers", () => {
  /** A fetch that only ends when its signal aborts (a frozen or restarting server). */
  const hanging = vi.fn((_path: string, init?: RequestInit) =>
    new Promise<Response>((_ok, fail) => {
      const s = init?.signal;
      if (s?.aborted) return fail(s.reason);
      s?.addEventListener("abort", () => fail(s.reason));
    }),
  );

  afterEach(() => vi.restoreAllMocks());

  it("a request nothing arrives for in IDLE_STALL_MS fails as a typed 'connection stalled', never as empty data; a slow answer is never cut", async () => {
    vi.useFakeTimers();
    vi.stubGlobal("fetch", hanging);
    const got = getSuggestions().catch((e) => e);
    await vi.advanceTimersByTimeAsync(IDLE_STALL_MS - 1000);   // far past the old 90 s: still waiting
    vi.stubGlobal("fetch", hanging);
    await vi.advanceTimersByTimeAsync(2000);
    const err = await got;
    expect(err).toBeInstanceOf(ApiError);
    expect([err.status, err.code]).toEqual([504, "connection_stalled"]);
    vi.useRealTimers();
  });

  it("a body that stops arriving stalls the same way; chunks keep it alive past the limit in total", async () => {
    vi.useFakeTimers();
    const enc = new TextEncoder();
    let push: (s: string) => void = () => undefined;
    let fail: (e: unknown) => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn((_p: string, init?: RequestInit) => {
      const body = new ReadableStream<Uint8Array>({
        start(c) {
          push = (t) => c.enqueue(enc.encode(t));
          fail = (e) => c.error(e);
          init?.signal?.addEventListener("abort", () => c.error(init.signal!.reason));
        },
      });
      return Promise.resolve(new Response(body, { status: 200 }));
    }));
    const got = getSuggestions().catch((e) => e);
    push('{"items":');
    await vi.advanceTimersByTimeAsync(IDLE_STALL_MS - 5000);
    push('[],');
    await vi.advanceTimersByTimeAsync(IDLE_STALL_MS - 5000);   // 230 s in total, never 120 s idle
    push('"status":"read"}');
    fail = () => undefined;
    const done = await Promise.race([got, vi.advanceTimersByTimeAsync(1).then(() => "waiting")]);
    expect(done).toBe("waiting");   // body not closed yet: still open, not cut
    await vi.advanceTimersByTimeAsync(IDLE_STALL_MS + 1000);
    const err = await got;
    expect([err.status, err.code]).toEqual([504, "connection_stalled"]);
    vi.useRealTimers();
  });

  it("leaves the caller's own cancel as a cancel, and never cuts a write", async () => {
    vi.stubGlobal("fetch", hanging);
    const own = new AbortController();
    const pending = getSuggestions(own.signal).catch((e) => e);
    own.abort();
    const err = await pending;
    expect(err).not.toBeInstanceOf(ApiError);
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 200 })));
    await expect(logout()).resolves.toBeUndefined();
  });
});

describe("an Ask stream the server stops feeding", () => {
  afterEach(() => vi.useRealTimers());

  it("is cut off after a minute of silence, keep-alives keep it open", async () => {
    vi.useFakeTimers();
    const enc = new TextEncoder();
    let push: ((s: string) => void) | undefined;
    const body = new ReadableStream<Uint8Array>({
      start(c) {
        push = (t) => c.enqueue(enc.encode(t));
        push('event: status\ndata: {"step":"understanding","message":"Reading","elapsed_ms":0}\n\n');
      },
    });
    vi.stubGlobal("fetch", vi.fn(async () => new Response(body, { status: 200 })));
    const events: AskEvent[] = [];
    const run = (async () => {
      for await (const e of ask({ question: "q" })) events.push(e);
    })();
    await vi.advanceTimersByTimeAsync(ASK_STALL_MS - 1000);
    push!(": keep-alive\n\n");          // still being worked on: the wait starts again
    await vi.advanceTimersByTimeAsync(ASK_STALL_MS - 1000);
    expect(events.map((e) => e.event)).toEqual(["status"]);
    await vi.advanceTimersByTimeAsync(2000);
    await run;
    expect(events.map((e) => e.event)).toEqual(["status", "error"]);
    expect((events[1].data as { code: string }).code).toBe("stream_interrupted");
  });

  it("yields early charts SSE events before the final answer arrives", async () => {
    const chart = { kind: "bar", title: "Monthly revenue", x: "month", labels: ["Jan"], series: [{ name: "rev", values: [100] }], rows: 1, shown: 1 };
    const events = await collect([
      `event: charts\ndata: ${JSON.stringify({ charts: [chart] })}\n\n`,
      `event: answer\ndata: ${JSON.stringify({ answer_id: "a1", direct_answer: "Done." })}\n\n`,
    ]);
    expect(events.map((e) => e.event)).toEqual(["charts", "answer"]);
    expect(events[0].event === "charts" ? events[0].data.charts : []).toHaveLength(1);
  });
});


describe("a record pane's reads (Home's detail)", () => {
  afterEach(() => {
    resetSessionCaches();
    vi.useRealTimers();
  });
  const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });

  it("reuses an answer read moments ago, never a stale one, nothing after a write, and reads again later", async () => {
    vi.useFakeTimers();
    const fetch = vi.fn(async (path: string) =>
      String(path).includes("stale") ? json({ section: "trail", stale_since: "2026-11-21T10:00:00Z" }) : json({ section: "trail", n: fetch.mock.calls.length }));
    vi.stubGlobal("fetch", fetch);
    const a = await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:x:1", undefined, true);
    const b = await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:x:1", undefined, true);
    expect(b).toEqual(a);
    expect(fetch).toHaveBeenCalledTimes(1);
    // a record page's own section read is never served from the pane's copy
    await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:x:1");
    expect(fetch).toHaveBeenCalledTimes(2);
    // a stale answer is asked for again
    await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:stale:1", undefined, true);
    await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:stale:1", undefined, true);
    expect(fetch).toHaveBeenCalledTimes(4);
    // any write drops what was kept
    await logout().catch(() => undefined);
    await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:x:1", undefined, true);
    const afterWrite = fetch.mock.calls.length;
    await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:x:1", undefined, true);
    expect(fetch.mock.calls.length).toBe(afterWrite);
    vi.advanceTimersByTime(PANE_REUSE_MS + 1);
    await getObjectSection("trail", "PurchaseOrder", "PurchaseOrder:x:1", undefined, true);
    expect(fetch.mock.calls.length).toBe(afterWrite + 1);
  });
});

const settle = () => new Promise((r) => setTimeout(r, 20));
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("a record read ahead on hover", () => {
  it("is read once, taken by the page's own read, and a second open reads again", async () => {
    resetSessionCaches();
    const f = vi.fn(async () => json({ type: "PurchaseOrder", object_id: "1", complete: true }));
    vi.stubGlobal("fetch", f);
    prefetchRecord("PurchaseOrder", "po 1");
    prefetchRecord("PurchaseOrder", "po 1");   // hovering again asks nothing more
    await settle();
    expect(f).toHaveBeenCalledTimes(2);        // the core read and the quick read, once each
    await getObject("PurchaseOrder", "po 1", undefined, true);
    expect(f).toHaveBeenCalledTimes(2);        // the page took the read already made
    await getObject("PurchaseOrder", "po 1", undefined, true);
    expect(f).toHaveBeenCalledTimes(3);        // a read ahead stands for one open only
  });

  it("is dropped by a write and by a sign-out, and a malformed type asks nothing", async () => {
    const f = vi.fn(async () => json({ complete: true, id: "x" }));
    vi.stubGlobal("fetch", f);
    prefetchRecord("../x", "1");
    prefetchRecord("PurchaseOrder", "");
    expect(f).not.toHaveBeenCalled();
    prefetchRecord("PurchaseOrder", "a");
    await settle();
    await saveInsight({ title: "t", question: "q", sql: "SELECT 1" } as never).catch(() => undefined);
    const before = f.mock.calls.length;
    await getObject("PurchaseOrder", "a", undefined, true);
    expect(f.mock.calls.length).toBe(before + 1);   // read again: nothing read before a write is reused
    await settle();
    prefetchRecord("PurchaseOrder", "b");
    await settle();
    resetSessionCaches();
    const mid = f.mock.calls.length;
    await getObject("PurchaseOrder", "b", undefined, true);
    expect(f.mock.calls.length).toBe(mid + 1);
  });
});

describe("the one-request dashboard", () => {
  it("hands each line over as it arrives, across chunk boundaries", async () => {
    const lines = [{ list: { scope: "self", items: [], measures: [] } }, { id: "a", result: { id: "a" } }, { id: "b", error: { code: "insight_not_ready", status: 503 } }];
    const text = lines.map((l) => JSON.stringify(l)).join("\n") + "\n";
    const cut = Math.floor(text.length / 2);
    const enc = new TextEncoder();
    vi.stubGlobal("fetch", vi.fn(async () => new Response(new ReadableStream<Uint8Array>({ start(c) { c.enqueue(enc.encode(text.slice(0, cut))); c.enqueue(enc.encode(text.slice(cut))); c.close(); } }), { status: 200 })));
    const got: unknown[] = [];
    await streamInsights((l) => got.push(l));
    expect(got).toEqual(lines);
  });
});

describe("Home's one-round-trip bundle", () => {
  const ok = (body: unknown) => ({ status: 200, body });
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  beforeEach(() => setBundlePrincipal("alice"));
  afterEach(() => {
    resetSessionCaches();
    setBundlePrincipal(null);
    window.sessionStorage.clear();
  });
  const kept = (principal: string, as = "", parts: unknown = { suggestions: ok({ status: "read", items: [{ old: true }] }) }) =>
    JSON.stringify({ at: Date.now(), principal, as, parts });
  const neverReaches = () => vi.fn(async () => new Response(JSON.stringify({ parts: { suggestions: ok({ status: "read", items: [{ fresh: true }] }) } }), { status: 200, headers: { "Content-Type": "application/json" } }));

  it("answers the reads it lists from one request, each with its own status", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (url !== "/api/home/bundle") throw new Error("a read made on its own: " + url);
      return json({ parts: {
        suggestions: ok({ status: "read", items: [{ x: 1 }] }),
        late: ok({ items: [], total: 0 }),
        approvals: { status: 503, body: { error: { code: "busy", message: "The Workbench is busy right now. Try again in a moment." } } },
      } });
    });
    vi.stubGlobal("fetch", fetchMock);
    startHomeBundle();
    startHomeBundle();   // once
    const [sug, late, appr] = await Promise.allSettled([getSuggestions(), getLateList(0, undefined, 100), getApprovals()]);
    expect(sug).toMatchObject({ status: "fulfilled", value: { items: [{ x: 1 }] } });
    expect(late.status).toBe("fulfilled");
    expect(appr.status).toBe("rejected");
    expect((appr as PromiseRejectedResult).reason).toBeInstanceOf(ApiError);
    expect((appr as PromiseRejectedResult).reason).toMatchObject({ status: 503, code: "busy" });
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it("a write drops the bundle read before it: a panel's Ask is read back from the server, never the bundle's not asked", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(url);
      if (url === "/api/home/bundle") return json({ parts: { late: ok({ items: [], total: 0, answer: { status: "not_asked" } }) } });
      if (url.startsWith("/api/panels/")) return json({ panel: "late_purchase_orders", status: "asking" });
      return json({ items: [], total: 0, answer: { status: "asking" }, reading: false });
    }));
    // the last kept bundle answers first, the fresh one (composed before the Ask) after
    window.sessionStorage.setItem("plx.home-bundle ", JSON.stringify({ at: Date.now(), principal: "alice", as: "", parts: { late: ok({ items: [], total: 0, answer: { status: "not_asked" } }) } }));
    startHomeBundle();
    expect((await getLateList(0, undefined, 100)).answer?.status).toBe("not_asked");
    await askPanel("late_purchase_orders");
    expect((await getLateList(0, undefined, 100)).answer?.status).toBe("asking");
    expect(calls.filter((c) => c.startsWith("/api/late"))).toHaveLength(1);
  });

  it("reads each part on its own when the bundle fails or lacks it, and never for a part that is still being read", async () => {
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(url);
      if (url === "/api/home/bundle") return json({ parts: { suggestions: ok({ reading: true }) } });
      return json({ status: "read", items: [] });
    }));
    startHomeBundle();
    await getSuggestions();   // reading in the bundle: asks for itself
    await getApprovals();     // not in the bundle: asks for itself
    expect(calls).toEqual(["/api/home/bundle", "/api/suggestions", "/api/approvals"]);
    resetSessionCaches();
    calls.length = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(url);
      if (url === "/api/home/bundle") return json({ error: { code: "internal" } }, 500);
      return json({ status: "read", items: [] });
    }));
    startHomeBundle();
    await getSuggestions();
    expect(calls).toEqual(["/api/home/bundle", "/api/suggestions"]);
  });

  it("shows the last kept bundle at once, then the fresh one, and never one read twice from the network", async () => {
    window.sessionStorage.setItem("plx.home-bundle ", JSON.stringify({ at: Date.now(), principal: "alice", as: "", parts: { suggestions: ok({ status: "read", items: [{ old: true }] }) } }));
    let release: () => void = () => undefined;
    const gate = new Promise<void>((r) => (release = r));
    const calls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls.push(url);
      await gate;
      return json({ parts: { suggestions: ok({ status: "read", items: [{ fresh: true }] }) } });
    }));
    const fresh = vi.fn();
    onHomeBundleFresh(fresh);
    startHomeBundle();
    expect(await getSuggestions()).toMatchObject({ items: [{ old: true }] });   // before the answer
    release();
    await vi.waitFor(() => expect(fresh).toHaveBeenCalledTimes(1));
    expect(await getSuggestions()).toMatchObject({ items: [{ fresh: true }] });
    expect(calls).toEqual(["/api/home/bundle"]);
    // kept for the next page load: the fresh one
    expect(JSON.parse(window.sessionStorage.getItem("plx.home-bundle ") ?? "{}").parts.suggestions.body.items).toEqual([{ fresh: true }]);
  });

  it("never shows a bundle kept for someone else or too long ago, and keeps no error", async () => {
    window.sessionStorage.setItem("plx.home-bundle ", JSON.stringify({ at: Date.now() - 31 * 60 * 1000, principal: "alice", as: "", parts: { suggestions: ok({ items: [{ old: true }] }) } }));
    vi.stubGlobal("fetch", vi.fn(async () => json({ parts: { suggestions: { status: 503, body: { error: { code: "busy" } } } } })));
    startHomeBundle();
    await expect(getSuggestions()).rejects.toMatchObject({ status: 503 });
    expect(JSON.parse(window.sessionStorage.getItem("plx.home-bundle ") ?? "{}").parts).toEqual({});
    resetSessionCaches();   // sign-out / another person: nothing kept
    expect(window.sessionStorage.getItem("plx.home-bundle ")).toBeNull();
  });

  it("never shows person A's kept bundle to person B on one tab, nor after a reload that finds nobody signed in", async () => {
    window.sessionStorage.setItem("plx.home-bundle ", kept("alice"));
    // a reload: the auth layer learns the principal first. B signs in on the same tab:
    setBundlePrincipal("bob");
    expect(window.sessionStorage.getItem("plx.home-bundle ")).toBeNull();   // dropped at once
    vi.stubGlobal("fetch", neverReaches());
    startHomeBundle();
    expect(await getSuggestions()).toMatchObject({ items: [{ fresh: true }] });   // never { old: true }
    // the session expired on the reload (401 on /api/me): nobody known, nothing kept stays
    window.sessionStorage.setItem("plx.home-bundle ", kept("bob"));
    setBundlePrincipal(null);
    expect(window.sessionStorage.getItem("plx.home-bundle ")).toBeNull();
    resetSessionCaches();
    vi.stubGlobal("fetch", neverReaches());
    startHomeBundle();   // no principal: never shown, never written
    await getSuggestions();
    expect(window.sessionStorage.getItem("plx.home-bundle ")).toBeNull();
  });

  it("keeps nothing from A's request that is still in flight when B signs in", async () => {
    let answer: (r: Response) => void = () => {};
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((res) => { answer = res; })));
    startHomeBundle();                 // A's request goes out
    setBundlePrincipal("bob");         // B signs in on the tab before it answers
    answer(json({ parts: { suggestions: ok({ status: "read", items: [{ aliceOnly: true }] }) } }));
    await Promise.resolve(); await new Promise((r) => setTimeout(r, 0));
    expect(window.sessionStorage.getItem("plx.home-bundle ")).toBeNull();   // not stored under B
    vi.stubGlobal("fetch", neverReaches());
    startHomeBundle();                 // B's own request: only B's answer is shown
    expect(await getSuggestions()).toMatchObject({ items: [{ fresh: true }] });
  });

  it("keeps a record that names another principal or view-as target out even if it is in the storage", async () => {
    window.sessionStorage.setItem("plx.home-bundle ", kept("bob"));        // a leftover written by someone else
    vi.stubGlobal("fetch", neverReaches());
    startHomeBundle();   // alice: the kept one is bob's, never shown
    expect(await getSuggestions()).toMatchObject({ items: [{ fresh: true }] });
    resetSessionCaches();
    setBundlePrincipal("alice");
    window.sessionStorage.setItem("plx.home-bundle ", kept("alice", "someone-else"));   // read while viewing as another
    vi.stubGlobal("fetch", neverReaches());
    startHomeBundle();
    expect(await getSuggestions()).toMatchObject({ items: [{ fresh: true }] });
    // and the kept record Alice's own fresh read leaves names her and no view-as target
    const own = JSON.parse(window.sessionStorage.getItem("plx.home-bundle ") ?? "{}");
    expect([own.principal, own.as]).toEqual(["alice", ""]);
  });
});


describe("getInsight polls a tile that is not stored yet", () => {
  const stored = (read_at: string) => new Response(JSON.stringify({ id: "t", read_at }), { status: 200, headers: { "Content-Type": "application/json" } });
  const filling = () => new Response(JSON.stringify({ error: { code: "insight_filling", message: "being prepared" } }), { status: 425, headers: { "Content-Type": "application/json" } });
  beforeEach(() => vi.useFakeTimers());
  afterEach(() => vi.useRealTimers());

  it("asks again every few seconds until stored, and not at all while the page is hidden", async () => {
    const calls: number[] = [];
    vi.stubGlobal("fetch", vi.fn(async () => { calls.push(1); return calls.length < 3 ? filling() : stored("2026-11-24T10:00:00Z"); }));
    let hidden = true;
    Object.defineProperty(document, "hidden", { configurable: true, get: () => hidden });
    const got = getInsight("t");
    await vi.advanceTimersByTimeAsync(0);
    expect(calls.length).toBe(1);
    await vi.advanceTimersByTimeAsync(60_000);
    expect(calls.length).toBe(1);               // hidden: no poll at all
    hidden = false;
    document.dispatchEvent(new Event("visibilitychange"));
    await vi.advanceTimersByTimeAsync(10_000);
    expect(calls.length).toBe(3);
    expect((await got).read_at).toBe("2026-11-24T10:00:00Z");
  });

  it("a Refresh draws the stored value, then waits for a newer one", async () => {
    const reads = ["2026-11-24T10:00:00Z", "2026-11-24T10:00:00Z", "2026-11-24T10:05:00Z"];
    vi.stubGlobal("fetch", vi.fn(async () => stored(reads.shift() as string)));
    Object.defineProperty(document, "hidden", { configurable: true, get: () => false });
    const seen: string[] = [];
    const got = getInsight("t", undefined, true, (old) => seen.push(old.read_at));
    await vi.advanceTimersByTimeAsync(10_000);
    expect(seen).toEqual(["2026-11-24T10:00:00Z"]);
    expect((await got).read_at).toBe("2026-11-24T10:05:00Z");
  });

  it("an explicit live run (again=true without onStored) passes live=true and returns immediately", async () => {
    const urls: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (input: RequestInfo | URL) => {
      urls.push(String(input));
      return stored("2026-11-28T12:00:00Z");
    }));
    const got = await getInsight("t", undefined, true);
    expect(urls).toEqual(["/api/insights/t?again=true&live=true"]);
    expect(got.read_at).toBe("2026-11-28T12:00:00Z");
  });

  it("backs off politely on 425 insight_filling up to 90s visible time, notifies onFilling, and surfaces a calm busy error after 90s", async () => {
    Object.defineProperty(document, "hidden", { configurable: true, get: () => false });
    const times: number[] = [];
    const t0 = Date.now();
    vi.stubGlobal("fetch", vi.fn(async () => {
      times.push(Date.now() - t0);
      return filling();
    }));
    let fillingCount = 0;
    const onStored = Object.assign(() => undefined, { onFilling: () => { fillingCount += 1; } });
    const pending = getInsight("cold", undefined, false, onStored).catch((e) => e);
    await vi.advanceTimersByTimeAsync(100_000);
    const err = await pending;
    expect(err).toBeInstanceOf(ApiError);
    expect(err.status).toBe(425);
    expect(err.code).toBe("insight_filling");
    expect(fillingCount).toBeGreaterThan(10);
    // First intervals back off 1.5s -> 2.0s -> 2.5s -> 3.0s
    expect(times[1] - times[0]).toBe(1500);
    expect(times[2] - times[1]).toBe(2000);
    expect(times[3] - times[2]).toBe(2500);
    expect(times[4] - times[3]).toBe(3000);
    // Kept retrying past 70s and stopped cleanly around 90s
    expect(times[times.length - 1]).toBeGreaterThanOrEqual(90_000);
    expect(times[times.length - 1]).toBeLessThan(96_000);
  });
});

describe("round-2 fetch deduplication and early-read preservation", () => {
  afterEach(() => {
    resetSessionCaches();
    delete (window as unknown as { __plxEarly?: unknown }).__plxEarly;
  });

  it("restores an early head read if the first caller aborts before it settles", async () => {
    let resolveEarly!: (v: { ok: boolean; status: number; body: unknown }) => void;
    const earlyP = new Promise<{ ok: boolean; status: number; body: unknown }>((r) => {
      resolveEarly = r;
    });
    (window as unknown as { __plxEarly?: Record<string, unknown> }).__plxEarly = {
      at: Date.now(),
      "r:/api/home/needs": earlyP,
    };
    const fetchMock = vi.fn(async () => json({ items: [{ id: "network" }] }));
    vi.stubGlobal("fetch", fetchMock);

    const ctl = new AbortController();
    const first = getHomeNeeds(ctl.signal);
    ctl.abort();
    await expect(first).rejects.toThrow();

    const second = getHomeNeeds();
    resolveEarly({ ok: true, status: 200, body: { items: [{ id: "from-early" }] } });
    const got = await second;
    expect(got).toEqual({ items: [{ id: "from-early" }] });
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("caches hot suggest and record-views reads and warms friendly records in parallel", async () => {
    const f = vi.fn(async (url: string) => {
      if (String(url).startsWith("/api/suggest")) return json({ query: "106001", source: "business", took_ms: 1, suggestions: [] });
      if (String(url) === "/api/records/views") return json({ views: [] });
      return json({ type: "PurchaseOrder", object_id: "PO:1", complete: true });
    });
    vi.stubGlobal("fetch", f);

    await getRecordViews();
    await getRecordViews();
    expect(f.mock.calls.filter((c) => c[0] === "/api/records/views")).toHaveLength(1);

    await suggest("106001", undefined, 10);
    await suggest("106001", undefined, 10);
    expect(f.mock.calls.filter((c) => String(c[0]).startsWith("/api/suggest"))).toHaveLength(1);

    resetSessionCaches();
    f.mockClear();
    prefetchFriendlyRecord("PurchaseOrder", "106001");
    await settle();
    const urls = f.mock.calls.map((c) => String(c[0]));
    expect(urls).toContain("/api/object/PurchaseOrder/106001?quick=1&core=1");
    expect(urls).toContain("/api/object/PurchaseOrder/106001?quick=1");
    expect(urls).toContain("/api/suggest?q=106001&limit=10");
  });

  it("persists SharePoint folders per principal in sessionStorage and drops them on principal switch", async () => {
    window.sessionStorage.clear();
    setBundlePrincipal("alice");
    const f1 = vi.fn(async () => json({ folders: [{ path: "Shared Documents/Ops", label: "Ops", drive_id: "", parent_id: "", site: "", file_count: 3, source: "postgres" }] }));
    vi.stubGlobal("fetch", f1);
    const first = await getSharePointFolders();
    expect(first.folders).toHaveLength(1);
    expect(f1).toHaveBeenCalledTimes(1);

    // Swap fetch mock (simulates page reload where auth check is in flight before setBundlePrincipal):
    // waits briefly for principal confirmation and hits sessionStorage with zero network call
    const f2 = vi.fn(async () => json({ folders: [] }));
    vi.stubGlobal("fetch", f2);
    setBundlePrincipal(null);
    // Re-seed alice's entry to simulate surviving browser sessionStorage across reload
    window.sessionStorage.setItem(
      "plx.fresh-session.v1  /api/sharepoint/folders",
      JSON.stringify({ at: Date.now(), principal: "alice", as: "", got: first }),
    );
    beginAuthCheck();
    const pendingReload = getSharePointFolders();
    settleAuth();
    setBundlePrincipal("alice");
    const reloaded = await pendingReload;
    expect(reloaded.folders).toHaveLength(1);
    expect(f2).not.toHaveBeenCalled();

    // Switching principal immediately drops alice's cached folders
    setBundlePrincipal("bob");
    const bob = await getSharePointFolders();
    expect(bob.folders).toEqual([]);
    expect(f2).toHaveBeenCalledTimes(1);
    setBundlePrincipal(null);
    window.sessionStorage.clear();
  });

  it("prefetchRouteData warms primary nav endpoints quietly and skips on Save-Data", async () => {
    window.sessionStorage.clear();
    resetSessionCaches();
    setBundlePrincipal("alice");
    const seen: { url: string; ahead?: string }[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        seen.push({ url: String(url), ahead: (init?.headers as Record<string, string>)?.["X-PLX-Ahead"] });
        return json({ views: [], rows: [], total: 0, facets: {} });
      }),
    );
    prefetchRouteData("/quality");
    await settle();
    expect(seen.map((s) => s.url)).toEqual(
      expect.arrayContaining(["/api/records/list?view=batches&q=&offset=0&facets=true&sort=realized_date&direction=desc"]),
    );
    expect(seen.every((s) => s.ahead === "1")).toBe(true);
    // the Records list pages are gone (owner 12-02): their address reads nothing ahead
    seen.length = 0;
    prefetchRouteData("/records");
    await settle();
    expect(seen).toHaveLength(0);

    // Respect Save-Data browser signal
    const origConn = (navigator as unknown as { connection?: unknown }).connection;
    Object.defineProperty(navigator, "connection", { value: { saveData: true }, configurable: true });
    seen.length = 0;
    prefetchRouteData("/team");
    await settle();
    expect(seen).toHaveLength(0);
    Object.defineProperty(navigator, "connection", { value: origConn, configurable: true });

    setBundlePrincipal(null);
    window.sessionStorage.clear();
  });

  it("deduplicates concurrent GETs and serves subsequent panel reads from fresh cache", async () => {
    resetSessionCaches();
    let release!: () => void;
    const gate = new Promise<void>((r) => {
      release = r;
    });
    const fetchMock = vi.fn(async (url: string) => {
      await gate;
      return json({ url, ok: true });
    });
    vi.stubGlobal("fetch", fetchMock);

    const p1 = getTeamPerson("k1");
    const p2 = getTeamPerson("k1");
    const w1 = getWeeklyReview("2026-11-09");
    const w2 = getWeeklyReview("2026-11-09");
    const s1 = getSource("mail://1");
    const s2 = getSource("mail://1");

    release();
    await Promise.all([p1, p2, w1, w2, s1, s2]);
    // 3 distinct endpoints, each fetched exactly once despite concurrent callers
    expect(fetchMock).toHaveBeenCalledTimes(3);

    // Re-opening the same panels within TTL hits cache with 0 network calls
    await Promise.all([getTeamPerson("k1"), getWeeklyReview("2026-11-09"), getSource("mail://1")]);
    expect(fetchMock).toHaveBeenCalledTimes(3);
  });

  it("rechecks a saved row on reopen while sharing simultaneous requests", async () => {
    resetSessionCaches();
    const handle = "sql://" + "ab".repeat(10) + "#saved=0.0." + "c".repeat(64);
    const fetchMock = vi.fn(async () => json({ handle }));
    vi.stubGlobal("fetch", fetchMock);
    prefetchSource(handle);
    await Promise.resolve();
    expect(fetchMock).not.toHaveBeenCalled();
    await Promise.all([getSource(handle), getSource(handle)]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
    await getSource(handle);
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });

  it("prefetchRecord also warms fast /api/biz/page for door-backed ontology records", async () => {
    resetSessionCaches();
    const seen: string[] = [];
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        seen.push(String(url));
        return json({ kind: "customer", title: "Northfield Bakery", complete: true });
      }),
    );

    prefetchRecord("Customer", "Customer:C1");
    await settle();

    const expectedBiz = bizPagePath("customer", { record: "Customer:C1" });
    expect(seen).toContain(expectedBiz);
    expect(peekPane(expectedBiz)).toMatchObject({ kind: "customer", title: "Northfield Bakery" });
  });
});

describe("a moved permission door while reads are under way (12-05)", () => {
  it("keeps the reads under way: a chat that just finished opens on the first click", async () => {
    const { noteAnswerHeaders } = await import("./read-store");
    const { getWorkThread, getAskChats } = await import("./api");
    resetSessionCaches();
    noteAnswerHeaders(new Headers({ "X-PLX-Door": "d1" }));   // the door the page holds
    const answer = (body: unknown) =>
      new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json", "X-PLX-Door": "d2" } });
    // each read honours its own abort, as the browser's fetch does
    const f = vi.fn((url: string, init?: RequestInit) => new Promise<Response>((resolve, reject) => {
      const signal = init?.signal;
      signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      const body = url.includes("/api/work-log/threads/")
        ? { thread: "ask:c1", name: "x", pinned: false, events: [], related: [], resume: { turns: [] } }
        : { available: true, chats: [] };
      // the thread answers first, under the moved door; the chat list is still being read
      setTimeout(() => resolve(answer(body)), url.includes("/api/work-log/threads/") ? 0 : 25);
    }));
    vi.stubGlobal("fetch", f);
    const [thread, chats] = await Promise.all([getWorkThread("ask:c1", undefined, true), getAskChats()]);
    expect(thread.thread).toBe("ask:c1");
    expect(chats.available).toBe(true);
    resetSessionCaches();
  });

  it("a sign-out still stops a read under way", async () => {
    const { getAskChats } = await import("./api");
    resetSessionCaches();
    const f = vi.fn((_url: string, init?: RequestInit) => new Promise<Response>((_resolve, reject) => {
      init?.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
    }));
    vi.stubGlobal("fetch", f);
    const read = getAskChats();
    await new Promise((r) => setTimeout(r, 5));
    resetSessionCaches("person");
    await expect(read).rejects.toMatchObject({ name: "AbortError" });
  });
});
