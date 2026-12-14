import { ApiError, incidentOf } from "./errors";
import { quiet, quietly } from "./quiet";
import { DOOR_HEADER, forgetAnswer, isSettledAnswer, rememberAnswer } from "./read-store";
import { viewingAs } from "./view-as";
import { decodeCompactWire } from "./wire-codec";

export interface CachedEtag {
  etag: string;
  text: string;
  body: unknown;
  door: string | null;
}

interface BatchClient {
  call(path: string, init: { signal: AbortSignal; ahead: boolean; extraHeaders?: Record<string, string> }): Promise<Response>;
  fetchJsonDirect<T>(path: string, signal?: AbortSignal, ahead?: boolean): Promise<T>;
  lookupCachedEtag(path: string): CachedEtag | undefined;
  recordEtagEntry(path: string, etag: string, text: string, body: unknown, door: string | null): void;
  discardEtag(path: string): void;
  readGeneration(): string;
}

// ---- Coalesced microtask GET /api/batch transport (with X-PLX-Wire: 1 + X-PLX-Batch-ETags) ----
interface BatchQueueItem {
  path: string;
  ahead: boolean;
  isQuiet: boolean;
  asKey: string;
  signal?: AbortSignal;
  resolve: (value: unknown) => void;
  reject: (reason: unknown) => void;
  aborted: boolean;
  onAbort?: () => void;
}
interface BatchSubResponse {
  path: string;
  status: number;
  etag?: string;
  body?: unknown;
}
const BATCH_MAX_ITEMS = 12;
const BATCH_ETAGS_HEADER_MAX = 6000;
const BATCH_FORBIDDEN_EXACT = new Set([
  "/api/batch",
  "/api/events",
  "/api/insights/all/stream",
  "/api/files/original",
  "/api/data-health/export",
  "/api/me",
]);

/** Keep the queue and protocol negotiation local to a single API client. */
export function createBatchTransport(client: BatchClient) {
  const { call, fetchJsonDirect, lookupCachedEtag, recordEtagEntry, discardEtag, readGeneration } = client;
  let batchTransportOverride: boolean | null = null;
  let batchUnsupported = false;
  let batchQueue: BatchQueueItem[] = [];
  let batchFlushScheduled = false;

  /** Override microtask GET /api/batch coalescing (null restores default: enabled in real browsers). */
  function setBatchTransportEnabled(enabled: boolean | null): void {
    batchTransportOverride = enabled;
    if (enabled === true) batchUnsupported = false;
  }

  function isUnitTestRuntime(): boolean {
    if (typeof globalThis !== "undefined" && "__vitest_worker__" in (globalThis as Record<string, unknown>)) return true;
    if (typeof navigator !== "undefined" && /jsdom/i.test(navigator.userAgent)) return true;
    return false;
  }

  function shouldUseBatchTransport(): boolean {
    if (viewingAs()) return false;
    if (batchTransportOverride !== null) return batchTransportOverride;
    if (batchUnsupported || typeof window === "undefined") return false;
    return !isUnitTestRuntime();
  }

  function canBatchPath(path: string): boolean {
    if (!path.startsWith("/api/") || path.length > 1024) return false;
    if (path.startsWith("/api/auth/") || path.startsWith("/api/suggest")) return false;
    if (/[\r\n\0\\]/.test(path)) return false;
    const base = path.split("?")[0];
    if (BATCH_FORBIDDEN_EXACT.has(base) || base.endsWith("/stream") || base.endsWith("/order-import")) return false;
    return true;
  }

  function dispatchBatchChunk(chunk: BatchQueueItem[]): void {
    const ahead = chunk[0].ahead;
    const isQuiet = chunk[0].isQuiet;
    const batchCtl = new AbortController();
    let liveCount = chunk.length;
    const cachedEtags = new Map<BatchQueueItem, CachedEtag>();
    const etagsMap: Record<string, string> = {};
    let etagChars = 2;

    for (const item of chunk) {
      if (item.onAbort && item.signal) item.signal.removeEventListener("abort", item.onAbort);
      const cached = lookupCachedEtag(item.path);
      if (cached) {
        cachedEtags.set(item, cached);
        const added = item.path.length + cached.etag.length + 6;
        if (etagChars + added <= BATCH_ETAGS_HEADER_MAX) {
          etagsMap[item.path] = cached.etag;
          etagChars += added;
        }
      }
      if (item.signal) {
        const onInflightAbort = () => {
          if (item.aborted) return;
          item.aborted = true;
          liveCount -= 1;
          item.reject(item.signal?.reason ?? new DOMException("aborted", "AbortError"));
          if (liveCount <= 0) batchCtl.abort();
        };
        item.onAbort = onInflightAbort;
        if (item.signal.aborted) {
          onInflightAbort();
        } else {
          item.signal.addEventListener("abort", onInflightAbort, { once: true });
        }
      }
    }
    if (liveCount <= 0) return;

    const fallbackOne = (item: BatchQueueItem) => {
      if (item.asKey !== (viewingAs()?.key ?? "")) {
        item.reject(new DOMException("View changed", "AbortError"));
        return;
      }
      const run = () => fetchJsonDirect(item.path, item.signal, item.ahead);
      (item.isQuiet ? quietly(run) : run()).then(item.resolve, item.reject);
    };
    const fallbackAll = () => {
      for (const item of chunk) {
        if (item.aborted) continue;
        if (item.onAbort && item.signal) item.signal.removeEventListener("abort", item.onAbort);
        fallbackOne(item);
      }
    };

    const qs = chunk.map((it) => `p=${encodeURIComponent(it.path)}`).join("&");
    const extraHeaders = Object.keys(etagsMap).length > 0 ? { "X-PLX-Batch-ETags": JSON.stringify(etagsMap) } : undefined;
    const began = readGeneration();

    const sendBatch = () => call(`/api/batch?${qs}`, { signal: batchCtl.signal, ahead, extraHeaders });
    (isQuiet ? quietly(sendBatch) : sendBatch())
      .then(async (res) => {
        const text = await res.text();
        let parsed: unknown;
        try {
          parsed = JSON.parse(text) as unknown;
        } catch {
          batchUnsupported = true;
          fallbackAll();
          return;
        }
        const isCompactWire = res.headers.get("x-plx-wire") === "1";
        const decoded = (isCompactWire ? decodeCompactWire(parsed) : parsed) as { items?: unknown } | null;
        if (!decoded || typeof decoded !== "object" || !Array.isArray(decoded.items)) {
          batchUnsupported = true;
          fallbackAll();
          return;
        }
        const subItems = decoded.items as BatchSubResponse[];
        const door = res.headers.get(DOOR_HEADER);
        const byPath = new Map<string, BatchSubResponse>();
        for (const s of subItems) {
          if (s && typeof s.path === "string" && !byPath.has(s.path)) byPath.set(s.path, s);
        }

        for (let i = 0; i < chunk.length; i++) {
          const item = chunk[i];
          if (item.onAbort && item.signal) item.signal.removeEventListener("abort", item.onAbort);
          if (item.aborted) continue;
          if (item.asKey !== (viewingAs()?.key ?? "")) {
            item.reject(new DOMException("View changed", "AbortError"));
            continue;
          }
          const sub = subItems[i]?.path === item.path ? subItems[i] : byPath.get(item.path);
          if (!sub || typeof sub.status !== "number") {
            fallbackOne(item);
            continue;
          }
          const cached = cachedEtags.get(item);
          if (sub.status === 304) {
            if (cached) {
              const freshDoor = door ?? cached.door;
              const freshEtag = typeof sub.etag === "string" && sub.etag ? sub.etag : cached.etag;
              if (began === readGeneration()) {
                rememberAnswer(item.path, cached.text, freshDoor, cached.body);
                if (freshEtag !== cached.etag) {
                  recordEtagEntry(item.path, freshEtag, cached.text, cached.body, freshDoor);
                }
              }
              item.resolve(cached.body);
            } else {
              fallbackOne(item);
            }
            continue;
          }
          if (sub.status >= 200 && sub.status < 300) {
            const body = sub.body;
            const storedText = JSON.stringify(body);
            if (began === readGeneration()) {
              rememberAnswer(item.path, storedText, door, body);
              if (typeof sub.etag === "string" && sub.etag && isSettledAnswer(body)) {
                recordEtagEntry(item.path, sub.etag, storedText, body, door);
              }
            }
            item.resolve(body);
            continue;
          }
          if (sub.status === 404 && began === readGeneration()) {
            discardEtag(item.path);
            forgetAnswer(item.path);
          }
          const errObj = (sub.body as { error?: { code?: unknown; message?: unknown } } | null)?.error;
          const msg = typeof errObj?.message === "string" ? errObj.message : undefined;
          const code = typeof errObj?.code === "string" ? errObj.code : `http_${sub.status}`;
          item.reject(new ApiError(sub.status, code, incidentOf(msg), msg?.slice(0, 600)));
        }
      })
      .catch((err) => {
        if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
          batchUnsupported = true;
          fallbackAll();
          return;
        }
        for (const item of chunk) {
          if (item.onAbort && item.signal) item.signal.removeEventListener("abort", item.onAbort);
          if (!item.aborted) item.reject(err);
        }
      });
  }

  function flushBatchQueue(): void {
    batchFlushScheduled = false;
    if (batchQueue.length === 0) return;
    const pending = batchQueue.filter((it) => !it.aborted);
    batchQueue = [];
    if (pending.length === 0) return;

    const groups = new Map<string, BatchQueueItem[]>();
    for (const item of pending) {
      if (item.asKey !== (viewingAs()?.key ?? "")) {
        if (item.onAbort) item.signal?.removeEventListener("abort", item.onAbort);
        item.reject(new DOMException("View changed", "AbortError"));
        continue;
      }
      const key = `${item.asKey}\0${item.ahead ? "1" : "0"}\0${item.isQuiet ? "1" : "0"}`;
      let grp = groups.get(key);
      if (!grp) {
        grp = [];
        groups.set(key, grp);
      }
      grp.push(item);
    }

    const runDirect = (only: BatchQueueItem) => {
      if (only.onAbort && only.signal) only.signal.removeEventListener("abort", only.onAbort);
      if (!only.aborted) {
        const run = () => fetchJsonDirect(only.path, only.signal, only.ahead);
        (only.isQuiet ? quietly(run) : run()).then(only.resolve, only.reject);
      }
    };

    for (const grp of groups.values()) {
      if (grp.length === 1) {
        runDirect(grp[0]);
        continue;
      }
      for (let i = 0; i < grp.length; i += BATCH_MAX_ITEMS) {
        const slice = grp.slice(i, i + BATCH_MAX_ITEMS);
        if (slice.length === 1) {
          runDirect(slice[0]);
        } else {
          dispatchBatchChunk(slice);
        }
      }
    }
  }

  function enqueueBatchGet<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
    if (signal?.aborted) return Promise.reject(signal.reason ?? new DOMException("aborted", "AbortError"));
    return new Promise<T>((resolve, reject) => {
      const item: BatchQueueItem = {
        path,
        ahead,
        isQuiet: quiet(),
        asKey: viewingAs()?.key ?? "",
        signal,
        resolve: resolve as (value: unknown) => void,
        reject,
        aborted: false,
      };
      if (signal) {
        const onQueuedAbort = () => {
          if (item.aborted) return;
          item.aborted = true;
          const idx = batchQueue.indexOf(item);
          if (idx >= 0) batchQueue.splice(idx, 1);
          reject(signal.reason ?? new DOMException("aborted", "AbortError"));
        };
        item.onAbort = onQueuedAbort;
        signal.addEventListener("abort", onQueuedAbort, { once: true });
      }
      batchQueue.push(item);
      if (!batchFlushScheduled) {
        batchFlushScheduled = true;
        queueMicrotask(flushBatchQueue);
      }
    });
  }

  return {
    setBatchTransportEnabled,
    resetSupport() { batchUnsupported = false; },
    get<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
      return shouldUseBatchTransport() && canBatchPath(path)
        ? enqueueBatchGet<T>(path, signal, ahead)
        : fetchJsonDirect<T>(path, signal, ahead);
    },
  };
}
