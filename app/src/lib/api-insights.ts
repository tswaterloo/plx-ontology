import { ApiError } from "./errors";
import { isSseHealthy, sseInvalidationEpoch } from "./use-read";
import { viewingAs } from "./view-as";
import {
  call,
  getBundlePrincipal,
  getFresh,
  getWritesSent,
  isPrincipalResolved,
  readGeneration,
  registerApiCacheHooks,
  seedFresh,
  waitForPrincipal,
  writeSessionFresh,
} from "./api-core";
import {
  getInsight,
  getInsightNews,
  getInsights,
  hasSessionInsightsNotServedCandidate,
  INSIGHT_FILL_WINDOW_MS,
  insightFillDelay,
  markInsightsServed,
  noteInsightsNotServed,
  putAwayInsightNews,
  readInsightsNotServed,
  type InsightStoredHandler,
} from "./api-insights-core";
export {
  getInsight,
  getInsightNews,
  getInsights,
  INSIGHT_FILL_WINDOW_MS,
  insightFillDelay,
  putAwayInsightNews,
  readInsightsNotServed,
  type InsightStoredHandler,
};
import type {
  ExportXlsxRequest,
  FilterEdit,
  InsightInfo,
  InsightList,
  InsightResult,
  InsightSave,
  InsightSchedule,
  StatementRead,
} from "./types";

/** How many tiles the one-response dashboard sends whole (about the first screen); the rest are
 * read from their stored value as they near the view. */
export const INSIGHTS_EAGER = 8;

/** One line of the one-response dashboard: your list first, then each chart as it was read
 * (its result, or its own error: one chart failing never fails the others; `later`: a measure
 * chart with nothing kept for you, which reads itself once it nears the view). */
export type InsightsLine =
  | { list: InsightList }
  | { id: string; result?: InsightResult; error?: { code: string; message?: string; status: number }; later?: boolean; waiting?: boolean };

/** What the dashboard showed last (per person and view-as): the next visit draws it at once,
 * then reads again and replaces it. Dropped on sign-out, any write and a view-as change. */
const insightsKept = new Map<string, { list: InsightList; tiles: Record<string, InsightResult> }>();
let insightsPrefetched: { as: string; idsKey: string; at: number; writes: number; sseEpoch: number; lines: InsightsLine[] } | null = null;
const INSIGHTS_PREFETCH_TTL_MS = 60_000;
let insightsHooksRegistered = false;
function ensureInsightsHooks(): void {
  if (insightsHooksRegistered) return;
  insightsHooksRegistered = true;
  registerApiCacheHooks({
    onWrite: () => {
      insightsKept.clear();
      insightsPrefetched = null;
    },
    onSessionReset: () => {
      insightsKept.clear();
      insightsPrefetched = null;
      insightsRun?.ctl.abort();
      insightsRun = null;
    },
    onSseInvalidation: () => {
      insightsPrefetched = null;
    },
    onPrincipalChange: () => {
      insightsKept.clear();
      insightsPrefetched = null;
    },
  });
}
const insightsKeptKey = () => viewingAs()?.key ?? "";
export function keptInsights(): { list: InsightList; tiles: Record<string, InsightResult> } | undefined {
  ensureInsightsHooks();
  return insightsKept.get(insightsKeptKey());
}
export function keepInsights(list: InsightList, tiles: Record<string, InsightResult>): void {
  ensureInsightsHooks();
  insightsKept.set(insightsKeptKey(), { list, tiles });
}

/** The whole dashboard in ONE request: `on` gets each line as it arrives (the list, then every
 * chart as it was read). Each chart was checked for your access on its own, server side.
 * The request belongs to the dashboard, not to the page showing it: leaving the page (or the
 * page reading again) only stops listening, the stream is never cancelled; a page opened while
 * it runs gets the lines already read, then the rest. It stops only when the session ends. */
interface InsightsRun {
  generation: string;
  as: string;
  idsKey: string;
  lines: InsightsLine[];
  listeners: Set<(line: InsightsLine) => void>;
  result: Promise<void>;
  ctl: AbortController;
  over: boolean;
}
let insightsRun: InsightsRun | null = null;


async function readInsightsStream(run: InsightsRun, background = false, ids?: readonly string[]): Promise<void> {
  // Stream the exact visible canvas tile IDs when known so every chart on screen arrives in
  // one parallel response instead of falling through to N follow-up GET /api/insights/{id} calls.
  const qs = ids !== undefined
    ? `/api/insights/all/stream?eager=${INSIGHTS_EAGER}&ids=${encodeURIComponent(ids.join(","))}`
    : `/api/insights/all/stream?eager=${INSIGHTS_EAGER}`;
  const res = await call(qs, { signal: run.ctl.signal, ahead: background });
  if (!res.body) throw new ApiError(502, "invalid_response");
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  const feed = (text: string) => {
    buf += text;
    let nl: number;
    while ((nl = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, nl).trim();
      buf = buf.slice(nl + 1);
      if (!line) continue;
      const got = JSON.parse(line) as InsightsLine;
      // Existing subscribers still receive their stream. Late lines must not seed
      // a new reader's cache or repopulate a cache invalidated during this run.
      const current = run.generation === readGeneration();
      if (current && "list" in got) {
        markInsightsServed(run.as);
        seedFresh("/api/insights", got.list, 60_000);
        writeSessionFresh("/api/insights", got.list);
      } else if (current && "result" in got && got.result) {
        markInsightsServed(run.as);
        const p = `/api/insights/${encodeURIComponent(got.id)}`;
        seedFresh(p, got.result, 60_000);
        writeSessionFresh(p, got.result);
      }
      run.lines.push(got);
      for (const f of [...run.listeners]) f(got);
    }
  };
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    feed(dec.decode(value, { stream: true }));
  }
  feed(dec.decode() + "\n");
}

function startInsightsRun(forceBackground = false, ids?: readonly string[]): InsightsRun {
  ensureInsightsHooks();
  const as = viewingAs()?.key ?? "";
  const idsKey = ids !== undefined ? ids.join(",") : "*";
  const generation = readGeneration();
  let run = insightsRun;
  if (!run || run.over || run.generation !== generation || run.as !== as || run.idsKey !== idsKey) {
    const background = forceBackground || keptInsights() !== undefined;
    const made: InsightsRun = { generation, as, idsKey, lines: [], listeners: new Set(), result: Promise.resolve(), ctl: new AbortController(), over: false };
    made.result = readInsightsStream(made, background, ids).finally(() => {
      made.over = true;
      if (insightsRun === made) insightsRun = null;
    });
    made.result.catch(() => undefined);
    insightsRun = made;
    run = made;
  }
  return run;
}

/** Quietly warm the Insights dashboard stream in background without firing deferred tile 425 storms. */
export function prefetchInsights(ids?: readonly string[]): Promise<void> {
  const as = viewingAs()?.key ?? "";
  if (as || readInsightsNotServed()) return Promise.resolve();
  const idsKey = ids !== undefined ? ids.join(",") : "*";
  if (
    insightsPrefetched &&
    insightsPrefetched.as === as &&
    insightsPrefetched.idsKey === idsKey &&
    insightsPrefetched.writes === getWritesSent() &&
    insightsPrefetched.sseEpoch === sseInvalidationEpoch() &&
    Date.now() - insightsPrefetched.at < INSIGHTS_PREFETCH_TTL_MS
  ) {
    return Promise.resolve();
  }
  const before = getWritesSent();
  const run = startInsightsRun(true, ids);
  return run.result
    .then(() => {
      if (run.generation !== readGeneration()) return;
      let list: InsightList | null = null;
      const tiles: Record<string, InsightResult> = {};
      for (const line of run.lines) {
        if ("list" in line) list = line.list;
        else if (line.result) tiles[line.id] = line.result;
      }
      if (list) {
        keepInsights(list, tiles);
        insightsPrefetched = { as, idsKey, at: Date.now(), writes: before, sseEpoch: sseInvalidationEpoch(), lines: [...run.lines] };
      }
    })
    .catch(() => undefined);
}

export function streamInsights(on: (line: InsightsLine) => void, signal?: AbortSignal, ids?: readonly string[], force = false): Promise<void> {
  if (signal?.aborted) return Promise.reject(signal.reason ?? new DOMException("aborted", "AbortError"));
  if (!force) {
    const blocked = readInsightsNotServed();
    if (blocked) return Promise.reject(blocked);
    if (!getBundlePrincipal() && !isPrincipalResolved() && hasSessionInsightsNotServedCandidate()) {
      return waitForPrincipal(signal).then(() => {
        if (signal?.aborted) throw signal.reason ?? new DOMException("aborted", "AbortError");
        const blockedAfter = readInsightsNotServed();
        if (blockedAfter) throw blockedAfter;
        return streamInsights(on, signal, ids, force);
      });
    }
  }
  const as = viewingAs()?.key ?? "";
  const idsKey = ids !== undefined ? ids.join(",") : "*";
  if (
    !force &&
    insightsPrefetched &&
    insightsPrefetched.as === as &&
    insightsPrefetched.idsKey === idsKey &&
    insightsPrefetched.writes === getWritesSent() &&
    insightsPrefetched.sseEpoch === sseInvalidationEpoch() &&
    Date.now() - insightsPrefetched.at < INSIGHTS_PREFETCH_TTL_MS
  ) {
    for (const line of insightsPrefetched.lines) on(line);
    return Promise.resolve();
  }
  const before = getWritesSent();
  const r = startInsightsRun(false, ids);
  for (const line of [...r.lines]) on(line);
  r.listeners.add(on);
  return new Promise<void>((resolve, reject) => {
    const stop = () => {
      r.listeners.delete(on);
      reject(signal?.reason ?? new DOMException("aborted", "AbortError"));
    };
    signal?.addEventListener("abort", stop, { once: true });
    r.result.then(
      () => {
        signal?.removeEventListener("abort", stop);
        r.listeners.delete(on);
        if (isSseHealthy() && r.generation === readGeneration() && r.lines.length > 0) {
          insightsPrefetched = { as, idsKey, at: Date.now(), writes: before, sseEpoch: sseInvalidationEpoch(), lines: [...r.lines] };
        }
        resolve();
      },
      (e) => {
        signal?.removeEventListener("abort", stop);
        r.listeners.delete(on);
        if (r.generation === readGeneration()) noteInsightsNotServed(e);
        reject(e);
      },
    );
  });
}

/** One insight read now with filters you changed or took out (its own conditions only); nothing kept. */
export async function readInsightFiltered(id: string, edits: FilterEdit[]): Promise<InsightResult> {
  const res = await call(`/api/insights/${encodeURIComponent(id)}/filtered`, { method: "POST", json: { edits } });
  return (await res.json()) as InsightResult;
}

/** An answer's query read now, as you, with filters you changed or took out; nothing saved. */
export async function readStatement(sql: string, edits: FilterEdit[]): Promise<StatementRead> {
  const res = await call("/api/statement/read", { method: "POST", json: { sql, edits } });
  return (await res.json()) as StatementRead;
}

/** Keep your own arrangement of the dashboard (the order of your charts, the ones taken off);
 * the dashboard comes back as it now is. */
export async function saveInsightLayout(order: string[], hidden: string[]): Promise<InsightList> {
  const res = await call("/api/insights/layout", { method: "PUT", json: { order, hidden } });
  return (await res.json()) as InsightList;
}

/** Pin a chart (or save a statement) to your dashboard; it reads again when opened. */
export async function saveInsight(body: InsightSave): Promise<InsightInfo> {
  const res = await call("/api/insights", { method: "POST", json: body });
  return (await res.json()) as InsightInfo;
}

export interface InsightAnswerSaveItem {
  title: string;
  sql?: string | null;
  measure?: string | null;
  by?: string | null;
  chart?: Record<string, unknown> | null;
}

export interface InsightAnswerSavePayload {
  title: string;
  summary?: string;
  question?: string;
  items: InsightAnswerSaveItem[];
}

export interface InsightAnswerPageOut {
  id: string;
  title: string;
  summary?: string | null;
  question?: string | null;
  created_at?: string | null;
  items: InsightInfo[];
}

/** Save a whole Ask answer (title, summary, charts/queries) as one Insights page for this reader. */
export async function saveInsightAnswer(body: InsightAnswerSavePayload): Promise<InsightAnswerPageOut> {
  const res = await call("/api/insights/save-answer", { method: "POST", json: body });
  return (await res.json()) as InsightAnswerPageOut;
}

/** List saved Ask answer pages owned by the signed-in reader. */
export async function getInsightPages(signal?: AbortSignal): Promise<{ pages: InsightAnswerPageOut[] }> {
  const blockedNow = readInsightsNotServed();
  if (blockedNow) throw blockedNow;
  if (!getBundlePrincipal() && !isPrincipalResolved() && hasSessionInsightsNotServedCandidate()) {
    await waitForPrincipal(signal);
    if (signal?.aborted) throw signal.reason ?? new DOMException("aborted", "AbortError");
    const blockedAfter = readInsightsNotServed();
    if (blockedAfter) throw blockedAfter;
  }
  const as = viewingAs()?.key ?? "";
  const began = readGeneration();
  try {
    const got = await getFresh<{ pages: InsightAnswerPageOut[] }>("/api/insights/pages", 30_000, signal);
    if (began === readGeneration()) markInsightsServed(as);
    return got;
  } catch (err) {
    if (began === readGeneration()) noteInsightsNotServed(err);
    throw err;
  }
}

/** Delete one saved Ask answer page owned by the signed-in reader. */
export async function deleteInsightPage(pageId: string): Promise<void> {
  await call(`/api/insights/pages/${encodeURIComponent(pageId)}`, { method: "DELETE" });
}

export type InsightWatchCreate = {
  measure: string;
  schedule: "hourly" | "daily" | "weekly";
  above?: number;
  below?: number;
  move_pct?: number;
  days?: number;
};

/** Create a deterministic SQL threshold or percent-move monitor over a governed measure. */
export async function createMeasureWatch(body: InsightWatchCreate): Promise<InsightInfo> {
  const res = await call("/api/insights/watch", { method: "POST", json: body });
  return (await res.json()) as InsightInfo;
}

/** A chart you were shown as a file (Excel with a live chart over its rows, PowerPoint, Word or PDF). */
export async function chartFile(chart: unknown, format: "xlsx" | "pptx" | "docx" | "pdf"): Promise<Blob> {
  const res = await call("/api/charts/file", { method: "POST", json: { chart, format } });
  return res.blob();
}

/** Export any chart, table or answer into one formatted Excel (.xlsx) workbook. */
export async function exportXlsx(req: ExportXlsxRequest): Promise<Blob> {
  const res = await call("/api/export/xlsx", { method: "POST", json: req });
  return res.blob();
}

/** Remove one of your saved insights. */
export async function deleteInsight(id: string): Promise<void> {
  await call(`/api/insights/${encodeURIComponent(id)}`, { method: "DELETE" });
}

/** When one of your saved insights runs by itself (as you) and when what it finds comes to you on Home. */
export async function setInsightSchedule(id: string, body: InsightSchedule): Promise<InsightInfo> {
  const res = await call(`/api/insights/${encodeURIComponent(id)}/schedule`, { method: "PUT", json: body });
  return (await res.json()) as InsightInfo;
}
