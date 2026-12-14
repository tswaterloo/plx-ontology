import { ApiError } from "./errors";
import { quiet, quietly } from "./quiet";
import { viewingAs } from "./view-as";
import {
  call,
  getBundlePrincipal,
  getJson,
  getSessionFresh,
  isPrincipalResolved,
  peekFresh,
  peekSessionFresh,
  readGeneration,
  readKey,
  registerApiCacheHooks,
  seedFresh,
  SESSION_INSIGHTS_UNAVAILABLE_PREFIX,
  shared,
  syncFreshFetch,
  waitForPrincipal,
  writeSessionFresh,
} from "./api-core";
import type { InsightList, InsightNewsList, InsightResult } from "./types";

const INSIGHTS_NOT_SERVED_TTL_MS = 60_000;
type InsightsNotServedEntry = { at: number; as: string; status: number; code: string; incident?: string; detail?: string };
let insightsNotServed: InsightsNotServedEntry | null = null;
let insightsServedKnown = false;
let insightsListInflight: { as: string; promise: Promise<unknown> } | null = null;
let insightsCoreHooksRegistered = false;

function ensureInsightsCoreHooks(): void {
  if (insightsCoreHooksRegistered) return;
  insightsCoreHooksRegistered = true;
  registerApiCacheHooks({
    onWrite: () => {
      insightsListInflight = null;
      insightsNotServed = null;
    },
    onSessionReset: () => {
      insightsNotServed = null;
      insightsServedKnown = false;
      insightsListInflight = null;
    },
    onSseInvalidation: () => {
      insightsListInflight = null;
      insightsNotServed = null;
    },
    onFetchChange: () => {
      insightsNotServed = null;
      insightsServedKnown = false;
      insightsListInflight = null;
    },
    onPrincipalChange: () => {
      insightsNotServed = null;
      insightsServedKnown = false;
      insightsListInflight = null;
    },
    onPrincipalFirstSet: () => {
      if (insightsNotServed) writeSessionInsightsNotServed(insightsNotServed);
    },
  });
}

export function hasSessionInsightsNotServedCandidate(): boolean {
  if (typeof window === "undefined") return false;
  try {
    const as = viewingAs()?.key ?? "";
    return window.sessionStorage.getItem(`${SESSION_INSIGHTS_UNAVAILABLE_PREFIX}${as}`) !== null;
  } catch {
    return false;
  }
}

function writeSessionInsightsNotServed(entry: InsightsNotServedEntry): void {
  if (typeof window === "undefined" || !getBundlePrincipal()) return;
  try {
    window.sessionStorage.setItem(
      `${SESSION_INSIGHTS_UNAVAILABLE_PREFIX}${entry.as}`,
      JSON.stringify({ ...entry, principal: getBundlePrincipal() }),
    );
  } catch {
    // private window / quota
  }
}

export function markInsightsServed(as?: string): void {
  ensureInsightsCoreHooks();
  insightsServedKnown = true;
  const scope = as ?? (viewingAs()?.key ?? "");
  if (insightsNotServed?.as === scope) insightsNotServed = null;
}

export function isInsightsServedKnown(): boolean {
  return insightsServedKnown;
}

export function getInsightsListInflight(as: string): Promise<unknown> | null {
  return insightsListInflight && insightsListInflight.as === as ? insightsListInflight.promise : null;
}

export function readInsightsNotServed(): ApiError | null {
  ensureInsightsCoreHooks();
  syncFreshFetch();
  const as = viewingAs()?.key ?? "";
  if (insightsNotServed && insightsNotServed.as === as) {
    if (Date.now() - insightsNotServed.at < INSIGHTS_NOT_SERVED_TTL_MS) {
      return new ApiError(insightsNotServed.status, insightsNotServed.code, insightsNotServed.incident, insightsNotServed.detail);
    }
    insightsNotServed = null;
  }
  if (typeof window !== "undefined" && getBundlePrincipal()) {
    try {
      const raw = window.sessionStorage.getItem(`${SESSION_INSIGHTS_UNAVAILABLE_PREFIX}${as}`);
      if (raw) {
        const parsed = JSON.parse(raw) as {
          at?: unknown;
          principal?: unknown;
          as?: unknown;
          status?: unknown;
          code?: unknown;
          incident?: unknown;
          detail?: unknown;
        } | null;
        if (
          parsed &&
          parsed.principal === getBundlePrincipal() &&
          parsed.as === as &&
          typeof parsed.at === "number" &&
          Date.now() - parsed.at < INSIGHTS_NOT_SERVED_TTL_MS &&
          typeof parsed.status === "number" &&
          typeof parsed.code === "string"
        ) {
          insightsNotServed = {
            at: parsed.at,
            as,
            status: parsed.status,
            code: parsed.code,
            incident: typeof parsed.incident === "string" ? parsed.incident : undefined,
            detail: typeof parsed.detail === "string" ? parsed.detail : undefined,
          };
          return new ApiError(insightsNotServed.status, insightsNotServed.code, insightsNotServed.incident, insightsNotServed.detail);
        }
      }
    } catch {
      // private window / quota
    }
  }
  return null;
}

function isInsightsNotServedError(err: unknown): err is ApiError {
  return err instanceof ApiError && err.status === 503 && (err.code === "not_served" || err.code === "insights_not_served");
}

export function noteInsightsNotServed(err: unknown): void {
  ensureInsightsCoreHooks();
  if (!isInsightsNotServedError(err)) return;
  const entry: InsightsNotServedEntry = {
    at: Date.now(),
    as: viewingAs()?.key ?? "",
    status: err.status,
    code: err.code,
    incident: err.incident,
    detail: err.detail,
  };
  insightsNotServed = entry;
  writeSessionInsightsNotServed(entry);
}

/** The insights you may see: the built-ins, then the ones you pinned or saved. */
export function getInsights(signal?: AbortSignal): Promise<InsightList> {
  const blockedNow = readInsightsNotServed();
  if (blockedNow) return Promise.reject(blockedNow);
  const as = viewingAs()?.key ?? "";
  const run = async (): Promise<InsightList> => {
    if (!getBundlePrincipal() && !isPrincipalResolved() && hasSessionInsightsNotServedCandidate()) {
      await waitForPrincipal(signal);
      const blockedAfter = readInsightsNotServed();
      if (blockedAfter) throw blockedAfter;
    }
    const began = readGeneration();
    try {
      const got = await getSessionFresh<InsightList>("/api/insights", 60_000, signal);
      if (began === readGeneration()) markInsightsServed(as);
      return got;
    } catch (err) {
      if (began === readGeneration()) noteInsightsNotServed(err);
      throw err;
    }
  };
  const tracked = run();
  if (!insightsListInflight || insightsListInflight.as !== as) {
    const entry = { as, promise: tracked.catch(() => undefined) };
    insightsListInflight = entry;
    void entry.promise.finally(() => {
      if (insightsListInflight === entry) insightsListInflight = null;
    });
  }
  return tracked;
}

/** Callback for a stored value during Refresh; may also carry `onFilling` for 425 warm-up. */
export type InsightStoredHandler = ((old: InsightResult) => void) & { onFilling?: () => void };

/** Polite retry window (visible time) while a cold insight warms after a deploy. */
export const INSIGHT_FILL_WINDOW_MS = 90_000;
const INSIGHT_FILL_DELAYS_MS = [1500, 2000, 2500, 3000] as const;
const INSIGHT_FILL_POLL_MS = 3000;

/** Polite backoff delay (1.5s -> 3s) between 425 insight_filling polls. */
export function insightFillDelay(attempt: number): number {
  const idx = Math.max(0, Math.min(attempt, INSIGHT_FILL_DELAYS_MS.length - 1));
  return INSIGHT_FILL_DELAYS_MS[idx];
}

/** Wait one poll interval while visible, pausing while the page is hidden; returns visible ms slept. */
function insightPause(signal?: AbortSignal, delayMs = INSIGHT_FILL_POLL_MS): Promise<number> {
  return new Promise((resolve) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    let startedAt = 0;
    const done = (slept: number) => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", wake);
      signal?.removeEventListener("abort", onAbort);
      resolve(slept);
    };
    const onAbort = () => done(startedAt ? Math.max(0, Date.now() - startedAt) : 0);
    const arm = () => {
      clearTimeout(timer);
      startedAt = Date.now();
      timer = setTimeout(() => done(delayMs), delayMs);
    };
    const wake = () => {
      if (!document.hidden) arm();
      else {
        clearTimeout(timer);
        startedAt = 0;
      }
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    document.addEventListener("visibilitychange", wake);
    if (document.hidden) return;
    arm();
  });
}

/** One insight as you read it (kept from your read of the last few minutes; `again`: read
 * now): its statement, rows, chart and the people they name. */
export async function getInsight(id: string, signal?: AbortSignal, again = false, onStored?: InsightStoredHandler): Promise<InsightResult> {
  const basePath = `/api/insights/${encodeURIComponent(id)}`;
  if (!again) {
    const blocked = readInsightsNotServed();
    if (blocked) throw blocked;
    if (!getBundlePrincipal() && !isPrincipalResolved() && hasSessionInsightsNotServedCandidate()) {
      await waitForPrincipal(signal);
      if (signal?.aborted) throw signal.reason ?? new DOMException("aborted", "AbortError");
      const blockedAfterPrincipal = readInsightsNotServed();
      if (blockedAfterPrincipal) throw blockedAfterPrincipal;
    }
    const cached = peekFresh<InsightResult>(basePath) ?? peekSessionFresh<InsightResult>(basePath, 60_000);
    if (cached) return cached;
    if (!insightsServedKnown) {
      await Promise.resolve();
      if (signal?.aborted) throw signal.reason ?? new DOMException("aborted", "AbortError");
      const blockedAfterTick = readInsightsNotServed();
      if (blockedAfterTick) throw blockedAfterTick;
      const as = viewingAs()?.key ?? "";
      const listWait = insightsListInflight && insightsListInflight.as === as ? insightsListInflight.promise : null;
      if (listWait) {
        await new Promise<void>((resolve, reject) => {
          if (signal?.aborted) return reject(signal.reason ?? new DOMException("aborted", "AbortError"));
          const onAbort = () => reject(signal?.reason ?? new DOMException("aborted", "AbortError"));
          signal?.addEventListener("abort", onAbort, { once: true });
          listWait.then(() => {
            signal?.removeEventListener("abort", onAbort);
            resolve();
          });
        });
        const blockedAfterList = readInsightsNotServed();
        if (blockedAfterList) throw blockedAfterList;
      }
    }
  }
  const background = quiet();
  const live = again && !onStored;
  let refreshing = again;
  let old: string | undefined;
  let fillingAttempt = 0;
  let refreshPollCount = 0;
  let visibleWaitedMs = 0;
  for (;;) {
    let delayMs = INSIGHT_FILL_POLL_MS;
    let countTowardWindow = false;
    const began = readGeneration();
    try {
      const query = live ? "?again=true&live=true" : refreshing ? "?again=true" : "";
      const path = `${basePath}${query}`;
      const fetchOne = (s?: AbortSignal) => (background ? quietly(() => getJson<InsightResult>(path, s)) : getJson<InsightResult>(path, s));
      const got = await (!refreshing && !live ? shared(`insight ${readKey(basePath)}`, fetchOne, signal) : fetchOne(signal));
      if (began === readGeneration()) insightsServedKnown = true;
      if (live || !again || !got.read_at || (old !== undefined && got.read_at !== old)) {
        if (began === readGeneration()) {
          seedFresh(basePath, got, 60_000);
          writeSessionFresh(basePath, got);
        }
        return got;
      }
      if (old === undefined) {
        old = got.read_at;
        onStored?.(got);
      } else if (++refreshPollCount >= 5) {
        return got;
      }
      refreshing = false;
      countTowardWindow = true;
    } catch (e) {
      if (began === readGeneration()) noteInsightsNotServed(e);
      const isFilling = e instanceof ApiError && (e.code === "insight_filling" || e.status === 425);
      if (!isFilling || signal?.aborted) throw e;
      onStored?.onFilling?.();
      if (visibleWaitedMs >= INSIGHT_FILL_WINDOW_MS) throw e;
      delayMs = insightFillDelay(fillingAttempt++);
      countTowardWindow = true;
    }
    const slept = await insightPause(signal, delayMs);
    if (signal?.aborted) throw new DOMException("aborted", "AbortError");
    if (countTowardWindow) visibleWaitedMs += slept;
  }
}

/** What your scheduled insights found that came to you (counts only; open one to read it live). */
export async function getInsightNews(signal?: AbortSignal): Promise<InsightNewsList> {
  const blockedNow = readInsightsNotServed();
  if (blockedNow) throw blockedNow;
  if (!getBundlePrincipal() && !isPrincipalResolved() && hasSessionInsightsNotServedCandidate()) {
    await waitForPrincipal(signal);
    if (signal?.aborted) throw signal.reason ?? new DOMException("aborted", "AbortError");
    const blockedAfter = readInsightsNotServed();
    if (blockedAfter) throw blockedAfter;
  }
  if (!insightsServedKnown) {
    await Promise.resolve();
    if (signal?.aborted) throw signal.reason ?? new DOMException("aborted", "AbortError");
    const blockedAfterTick = readInsightsNotServed();
    if (blockedAfterTick) throw blockedAfterTick;
    const as = viewingAs()?.key ?? "";
    const listWait = insightsListInflight && insightsListInflight.as === as ? insightsListInflight.promise : null;
    if (listWait) {
      await new Promise<void>((resolve, reject) => {
        if (signal?.aborted) return reject(signal.reason ?? new DOMException("aborted", "AbortError"));
        const onAbort = () => reject(signal?.reason ?? new DOMException("aborted", "AbortError"));
        signal?.addEventListener("abort", onAbort, { once: true });
        listWait.then(() => {
          signal?.removeEventListener("abort", onAbort);
          resolve();
        });
      });
      const blockedAfterList = readInsightsNotServed();
      if (blockedAfterList) throw blockedAfterList;
    }
  }
  const as = viewingAs()?.key ?? "";
  const began = readGeneration();
  try {
    const got = await getSessionFresh<InsightNewsList>("/api/insight-news", 30_000, signal);
    if (began === readGeneration()) markInsightsServed(as);
    return got;
  } catch (err) {
    if (began === readGeneration()) noteInsightsNotServed(err);
    throw err;
  }
}

/** Put one away: it leaves Home. */
export async function putAwayInsightNews(runId: string): Promise<void> {
  await call(`/api/insight-news/${encodeURIComponent(runId)}/seen`, { method: "POST" });
}
