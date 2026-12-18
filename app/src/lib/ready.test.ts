import { afterEach, describe, expect, it, vi } from "vitest";
import { renderHook } from "@testing-library/react";
import { resetReady, usePageReady, watchReady } from "./ready";
import { getRecurring } from "./api";
import { resetSessionCaches } from "./session-cache";

const tick = (ms = 15) => new Promise((r) => setTimeout(r, ms));
// ready is said two timer tasks after the last change (watchReady): on a loaded runner those tasks
// can run after a fixed 15 ms wait, so "becomes ready" is waited for, never assumed after a tick
const becomesReady = () => vi.waitFor(() => expect(document.body.dataset.ready).toBe("1"), { timeout: 2000, interval: 5 });
afterEach(() => {
  vi.unstubAllGlobals();
  resetSessionCaches();
});

describe("body data-ready (W6)", () => {
  it("is set only when no own read is in flight and no section is unread, and cleared as soon as one starts", async () => {
    let answer: (r: Response) => void = () => undefined;
    vi.stubGlobal("fetch", vi.fn(() => new Promise<Response>((r) => (answer = r))));
    const stop = watchReady();
    await becomesReady();   // nothing to wait for
    const read = getRecurring();
    expect(document.body.dataset.ready).toBeUndefined();
    await tick();
    expect(document.body.dataset.ready).toBeUndefined();   // still reading
    answer(new Response("{}", { status: 200, headers: { "Content-Type": "application/json" } }));
    await read;
    await becomesReady();
    const hook = renderHook(({ d }) => usePageReady(d), { initialProps: { d: false } });
    expect(document.body.dataset.ready).toBeUndefined();   // a declared section is unread
    hook.rerender({ d: true });
    await becomesReady();
    resetReady();   // a new page
    expect(document.body.dataset.ready).toBeUndefined();
    stop();
  });
});
