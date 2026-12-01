import { afterEach, describe, expect, it, vi } from "vitest";
import { HOVER_PREFETCH_MS, cancelHoverPrefetch, hoverPrefetchProps, scheduleHoverPrefetch } from "./prefetch";
import { resetSessionCaches } from "./session-cache";

describe("hover prefetch helper", () => {
  afterEach(() => {
    vi.useRealTimers();
    resetSessionCaches();
  });

  it("debounces hover by HOVER_PREFETCH_MS and cancels on leave", () => {
    vi.useFakeTimers();
    const fn = vi.fn();
    const props = hoverPrefetchProps("row:1", fn);

    props.onMouseEnter?.();
    vi.advanceTimersByTime(HOVER_PREFETCH_MS - 10);
    expect(fn).not.toHaveBeenCalled();

    // Quick pass-over cancels before firing
    props.onMouseLeave?.();
    vi.advanceTimersByTime(200);
    expect(fn).not.toHaveBeenCalled();

    // Sustained hover fires once
    props.onMouseEnter?.();
    vi.advanceTimersByTime(HOVER_PREFETCH_MS);
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it("fires immediately on focus or pointerDown and clears any pending hover timer", () => {
    vi.useFakeTimers();
    const fn = vi.fn();
    const props = hoverPrefetchProps("tab:weekly", fn);

    props.onMouseEnter?.();
    props.onPointerDown?.();
    expect(fn).toHaveBeenCalledTimes(1);

    // Original hover timer was cancelled, so advancing time does not double-fire
    vi.advanceTimersByTime(HOVER_PREFETCH_MS * 2);
    expect(fn).toHaveBeenCalledTimes(1);

    props.onFocus?.();
    expect(fn).toHaveBeenCalledTimes(2);
  });

  it("cancels pending timers on session reset and respects Save-Data", () => {
    vi.useFakeTimers();
    const fn = vi.fn();
    scheduleHoverPrefetch("k1", fn);
    resetSessionCaches();
    vi.advanceTimersByTime(HOVER_PREFETCH_MS * 2);
    expect(fn).not.toHaveBeenCalled();

    const origConn = (navigator as unknown as { connection?: unknown }).connection;
    Object.defineProperty(navigator, "connection", { value: { saveData: true }, configurable: true });
    try {
      scheduleHoverPrefetch("k2", fn);
      vi.advanceTimersByTime(HOVER_PREFETCH_MS * 2);
      expect(fn).not.toHaveBeenCalled();
    } finally {
      cancelHoverPrefetch("k2");
      Object.defineProperty(navigator, "connection", { value: origConn, configurable: true });
    }
  });
});
