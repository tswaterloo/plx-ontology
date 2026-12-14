import { ApiError } from "./errors";
import { searchTermOf } from "./format";
import { isSavedRowHandle } from "./saved-row";
import {
  call,
  getFresh,
  getJson,
  getShared,
  getSessionFreshRead,
  peekFresh,
  readGeneration,
  readKey,
  registerApiCacheHooks,
  seedFresh,
  shared,
  shouldSkipPrefetch,
  warmPaneJson,
} from "./api-core";
import type {
  BizKind,
  LateList,
  ObjectPage,
  PanelAnswer,
  SourceView,
  SuggestResponse,
} from "./types";

export type RecordListRead = {
  filters?: Record<string, string>;
  q?: string;
  sort?: string;
  direction?: string;
  offset?: number;
  facets?: boolean;
};

/** The exact path of one Records list read. Filter keys are sorted so the same logical
 * filters always make the same path (the read store keys by this string). */
export function recordListPath(view: string, f: RecordListRead): string {
  const q = new URLSearchParams({
    view,
    q: f.q ?? "",
    offset: String(Math.max(0, Math.floor(f.offset ?? 0))),
    facets: String(f.facets ?? true),
  });
  if (f.sort) q.set("sort", f.sort);
  if (f.direction) q.set("direction", f.direction);
  const filters = Object.entries(f.filters ?? {})
    .filter(([, v]) => v)
    .sort(([a], [b]) => a.localeCompare(b));
  for (const [k, v] of filters) q.append("f", `${k}:${v}`);
  return `/api/records/list?${q.toString()}`;
}

export function getLateList(offset = 0, signal?: AbortSignal, limit = 25, stale = false): Promise<LateList> {
  const n = Math.min(100, Math.max(1, Math.floor(limit)));
  return getSessionFreshRead<LateList>(
    `/api/late?offset=${Math.max(0, Math.floor(offset))}&limit=${n}${stale ? "&stale=true" : ""}`,
    30_000,
    signal,
  );
}

/** Ask a screen's panel now, as you (you added it, or pressed Ask or Ask again): the model works
 *  it out from the data in the background and pins its answer for you (operator_api/panel_answers.py). */
export async function askPanel(panel: string): Promise<PanelAnswer> {
  return (await (await call(`/api/panels/${encodeURIComponent(panel)}/ask`, { method: "POST" })).json()) as PanelAnswer;
}

export function suggest(q: string, signal?: AbortSignal, limit = 8): Promise<SuggestResponse> {
  const n = Math.max(1, Math.min(20, Math.floor(limit)));
  const path = `/api/suggest?q=${encodeURIComponent(searchTermOf(q).slice(0, 100))}&limit=${n}`;
  const hit = peekFresh<SuggestResponse>(path);
  if (hit !== undefined) return Promise.resolve(hit);
  if (signal) {
    const began = readGeneration();
    return getJson<SuggestResponse>(path, signal).then((v) => {
      if (began === readGeneration()) seedFresh(path, v, 30_000);
      return v;
    });
  }
  return getFresh<SuggestResponse>(path, 30_000);
}

export function bizPagePath(kind: BizKind, key: { h?: string; chain?: string; record?: string }): string {
  const q = new URLSearchParams({ kind });
  if (key.h) q.set("h", key.h);
  if (key.chain) q.set("chain", key.chain);
  if (key.record && !key.h) q.set("record", key.record);
  return `/api/biz/page?${q.toString()}`;
}

/** Projection type names (PurchaseOrder, SalesOrder, ...). Anything else fails closed. */
const OBJECT_TYPE = /^[A-Za-z][A-Za-z0-9_]{0,59}$/;

export function isObjectType(t: string): boolean {
  return OBJECT_TYPE.test(t);
}

const AHEAD_RECORD_MS = 15_000;
const AHEAD_RECORD_MAX = 4;
const recordAhead = new Map<string, { at: number; read: Promise<unknown>; ctl: AbortController }>();

export function cancelPrefetchRecords(): void {
  const pending = [...recordAhead.values()];
  recordAhead.clear();
  for (const e of pending) e.ctl.abort();
}

let recordHooksRegistered = false;
function ensureRecordHooks(): void {
  if (recordHooksRegistered) return;
  recordHooksRegistered = true;
  registerApiCacheHooks({
    onWrite: () => recordAhead.clear(),
    onSessionReset: cancelPrefetchRecords,
  });
}

export function takeAhead<T>(path: string, signal?: AbortSignal): Promise<T> | null {
  const k = readKey(path);
  const hit = recordAhead.get(k);
  if (!hit) return null;
  recordAhead.delete(k);
  if (Date.now() - hit.at >= AHEAD_RECORD_MS) {
    hit.ctl.abort();
    return null;
  }
  if (!signal) return hit.read as Promise<T>;
  if (signal.aborted) {
    hit.ctl.abort(signal.reason);
    return null;
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => {
      hit.ctl.abort(signal.reason);
      reject(signal.reason ?? new DOMException("aborted", "AbortError"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    (hit.read as Promise<T>).then(
      (v) => {
        signal.removeEventListener("abort", onAbort);
        resolve(v);
      },
      (err) => {
        signal.removeEventListener("abort", onAbort);
        reject(err);
      },
    );
  });
}

const RECORD_PREFETCH_DOOR_KIND: Readonly<Record<string, BizKind>> = {
  PurchaseOrder: "purchase_order",
  SalesOrder: "sales_order",
  Customer: "customer",
  Supplier: "supplier",
  Product: "product",
  Batch: "batch",
  SupplierInvoice: "supplier_invoice",
  PurchaseInvoice: "supplier_invoice",
  RelSageApOpenDocument: "supplier_invoice",
};

/** Read a record's page ahead (its link is hovered or focused), once; a failure is dropped. */
export function prefetchRecord(type: string, id: string): void {
  ensureRecordHooks();
  if (shouldSkipPrefetch() || !isObjectType(type) || !id || id.length > 700) return;
  const doorKind = RECORD_PREFETCH_DOOR_KIND[type];
  if (doorKind && id.startsWith(`${type}:`)) {
    warmPaneJson(bizPagePath(doorKind, { record: id }));
  }
  const now = Date.now();
  for (const [key, item] of recordAhead) {
    if (now - item.at >= AHEAD_RECORD_MS) {
      recordAhead.delete(key);
      item.ctl.abort();
    }
  }
  const base = `/api/object/${type}/${encodeURIComponent(id)}`;
  const corePath = `${base}?quick=1&core=1`;
  const quickPath = `${base}?quick=1`;
  const reads: [string, (signal: AbortSignal) => Promise<unknown>][] = [
    [corePath, (s) => shared(readKey(corePath), (ss) => getJson<ObjectPage>(corePath, ss, true), s)],
    [quickPath, (s) => shared(readKey(quickPath), (ss) => getJson<ObjectPage>(quickPath, ss, true), s)],
  ];
  for (const [path, run] of reads) {
    const k = readKey(path);
    const have = recordAhead.get(k);
    if (have && now - have.at < AHEAD_RECORD_MS) continue;
    while (recordAhead.size >= AHEAD_RECORD_MAX) {
      const oldest = recordAhead.keys().next().value;
      if (oldest === undefined) break;
      const old = recordAhead.get(oldest);
      recordAhead.delete(oldest);
      old?.ctl.abort();
    }
    const ctl = new AbortController();
    const entry = { at: now, ctl, read: run(ctl.signal) };
    recordAhead.set(k, entry);
    entry.read.catch(() => {
      if (recordAhead.get(k) === entry) recordAhead.delete(k);
    });
  }
}

/** Warm a friendly record link (/po/106001, /customer/..., /supplier/...) on hover or pointerdown:
 * starts the object reads AND the suggest lookup in parallel so opening has zero waterfall. */
export function prefetchFriendlyRecord(type: string, ref: string): void {
  if (!isObjectType(type) || !ref || ref.length > 100) return;
  prefetchRecord(type, ref);
  void suggest(ref, undefined, 10).catch(() => undefined);
}

export function exploreReadPath(type: string, id: string): string {
  return `/api/explore/${type}/${encodeURIComponent(id)}`;
}

export function historyReadPath(type: string, id: string, cursor?: string | null): string {
  const qs = cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
  if (type === "PurchaseOrder") return `/api/page/history/${encodeURIComponent(id)}${qs}`;
  return `/api/history/${type}/${encodeURIComponent(id)}${qs}`;
}

export function impactWhyPath(type: string, id: string): string {
  return `/api/object-impact/why/${type}/${encodeURIComponent(id)}`;
}

/** `lines`: a calculation's records one per line (default: one per document, with its line count). */
export function sourceReadPath(handle: string, textOffset = 0, lines = false): string {
  const off = Number.isSafeInteger(textOffset) && textOffset > 0 ? `&text_offset=${textOffset}` : "";
  return `/api/source?handle=${encodeURIComponent(handle)}${off}${lines ? "&lines=true" : ""}`;
}

export function getSource(handle: string, textOffset = 0, signal?: AbortSignal, ahead = false, lines = false): Promise<SourceView> {
  if (!handle || handle.length < 3 || handle.length > 2000) return Promise.reject(new ApiError(404, "not_found"));
  const path = sourceReadPath(handle, textOffset, lines);
  // Coalesce concurrent readers, but recheck permission on every later open.
  if (isSavedRowHandle(handle)) return getShared<SourceView>(path, signal);
  return getFresh<SourceView>(path, 60_000, signal, ahead);
}
