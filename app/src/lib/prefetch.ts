"use client";

import { shouldSkipPrefetch } from "./api";
import { onSessionReset } from "./session-cache";

/** Debounce before hover intent triggers a background prefetch (fast pass-overs cost 0; real hovers warm before click). */
export const HOVER_PREFETCH_MS = 85;

const timers = new Map<string, ReturnType<typeof setTimeout>>();

onSessionReset(() => {
  for (const t of timers.values()) clearTimeout(t);
  timers.clear();
});

/** Cancel a pending hover prefetch timer for `key`. */
export function cancelHoverPrefetch(key: string): void {
  const t = timers.get(key);
  if (t !== undefined) {
    clearTimeout(t);
    timers.delete(key);
  }
}

/** Schedule `fn` after `delayMs` of uninterrupted hover, deduplicated by `key`. */
export function scheduleHoverPrefetch(key: string, fn: () => void, delayMs = HOVER_PREFETCH_MS): void {
  if (!key || shouldSkipPrefetch()) return;
  cancelHoverPrefetch(key);
  if (delayMs <= 0) {
    fn();
    return;
  }
  timers.set(
    key,
    setTimeout(() => {
      timers.delete(key);
      if (!shouldSkipPrefetch()) fn();
    }, delayMs),
  );
}

/** Fire `fn` immediately on explicit focus or pointer-down intent (cancelling any pending hover timer). */
export function triggerPrefetchNow(key: string, fn: () => void): void {
  if (!key || shouldSkipPrefetch()) return;
  cancelHoverPrefetch(key);
  fn();
}

/** Reusable event handlers for any interactive link, tab, row, or drawer trigger. */
export function hoverPrefetchProps(key: string | null | undefined, fn: () => void, delayMs = HOVER_PREFETCH_MS) {
  if (!key) return {};
  return {
    onMouseEnter: () => scheduleHoverPrefetch(key, fn, delayMs),
    onMouseLeave: () => cancelHoverPrefetch(key),
    onFocus: () => triggerPrefetchNow(key, fn),
    onPointerDown: () => triggerPrefetchNow(key, fn),
  };
}
