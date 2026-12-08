// The one client for operator_api (operator_api/openapi.json). Same-origin
// /api/* (Caddy in production, a Next rewrite in development). Identity is a
// Microsoft access token (Authorization: Bearer, via MSAL) in Entra mode, or
// the HttpOnly session cookie that /api/auth/dev-login sets in dev/mock mode.

import { ApiError, apiErrorFrom, incidentOf } from "./errors";
import { searchTermOf } from "./format";
import { quiet, quietly } from "./quiet";
import { registerFreshPeeker, rereadActive, writeEpoch } from "./use-read";
import { DOOR_HEADER, forgetAnswer, isSettledAnswer, noteAnswerHeaders, noteOwnWrite, rememberAnswer, SESSION_HEADER, writeKeepsReads } from "./read-store";
import { onSessionReset } from "./session-cache";
import { SseParser } from "./sse";
import { ownPath, setViewingAs, VIEW_AS_HEADER, viewingAs } from "./view-as";
import type { CardEvidence, AskActiveRun, AskChatUpdate, AskChats, AskRunStop, AskPersonAnswered, AskPersonReply, DataHealth, RecordList, DocList, RecordViews, Explore, LabourPage, LateList, PoClosure, RecordAsOf, RecordHistory,
  AskObserved, EmailDraftPrepared, EmailDraftRequest, ExportXlsxRequest, FilterEdit, GapList, MeasureCandidate, MeasureCandidateApprove, MeasureCandidateDismiss, MeasureCandidateList, MeasureCandidatePropose, MeasureCandidateStatus, StatementRead, InsightInfo, InsightList, InsightNewsList, InsightResult, InsightSave, InsightSchedule, MemoryItem, MemoryItems, MemoryPeople, MemorySave, Template, TemplateDocType, TemplateFilled, TemplateList, TemplateProposal, TemplateSave, TemplateSuggestions,
  WriteApprove, WriteExecute, WriteIntentList, WriteIntentView, WritePreview,
  ActionConfirm,
  ActionPreview,
  ActionRequest,
  ActionResult,
  ActionStates,
  ActionsLog,
  AlertPlaybook,
  AskEvent,
  AskOptionalityCatalog,
  AskOptionalityResolution,
  AskOptionalityResolveRequest,
  AskRequest,
  AuthConfig,
  Briefing,
  BriefingItems,
  BriefingPages,
  BriefingUnjudged,
  BriefingSeen,
  BriefingView,
  Brief,
  RecordPack,
  AlertKinds, AlertAudience,
  MeetingFollowUpResponse,
  MyActionItemsResponse,
  ApprovalsQueue,
  LabelChanges,
  LabelRevisions,
  ReplyTriage,
  AutopilotArea,
  AutopilotAudit,
  AutopilotDecisionRequest,
  AutopilotItem,
  AutopilotSwitches,
  AutopilotScorecard,
  TrustPage,
  FeedStates,
  AutopilotCatalog,
  AutopilotDraftKept,
  AutopilotMode,
  AutopilotReplay,
  AutopilotSchedules,
  RecurringChange,
  RecurringInstruction,
  RecurringInstructions,
  RecurringKeep,
  AutopilotWorkflowDetail,
  AutopilotWorkflowDraft,
  TeamView,
  Workload,
  WorkloadGrants,
  WorkloadGrantSheet,
  TeamPersonDetail,
  UpcomingMeetings,
  WatcherItemState,
  WatcherItemStateRequest,
  WorkLogKind,
  WorkLogOrganise,
  WorkLogPage,
  WorkLogSave,
  WorkLogThread,
  DevLoginResponse,
  FeedbackEntry,
  FeedbackList,
  FeedbackRequest,
  FeedbackResponse,
  FeedbackStatus,
  ItemFeedbackRequest,
  NoteFeedbackRequest,
  NotebookCheckRequest,
  NotebookNote,
  HomeResponse,
  HomeNeeds,
  SidebarResponse,
  Me,
  ObjectPage,
  ObjectSection,
  SectionName,
  SourceView,
  FileList,
  SourceRecords,
  SuggestResponse,
  BizKind,
  BizPage,
  Suggestions,
  ImpactPanel,
  Watchlist,
  WatchFollow,
  WatchRule,
  WatchRuleDraft,
  WatchRuleDeleted,
  WatchReadResult,
  TimeSaved,
  UploadPreview,
  PreparedWrite,
  EntryHold,
  EntryConfirm,
  DocFillRequest,
  InstructFill,
  ViewAsPeople,
  LearnedTemplates,
  CurrencyAuditResponse,
  LearningHealthResponse,
} from "./types";

type TokenProvider = () => Promise<string | null>;
let tokenProvider: TokenProvider | null = null;

/** Entra mode installs a provider; dev/mock mode leaves none (cookie session). */
export function setTokenProvider(p: TokenProvider | null) {
  tokenProvider = p;
}

// The page's reads may start before the sign-in check has chosen cookie or Microsoft token
// (W1: nothing waits for /api/me). In Microsoft mode such a read goes without the token and is
// refused (401); it is then sent once more when the check has installed the provider. In
// cookie mode a 401 is the answer, as before.
let authPending = false;
let authSettledP: Promise<void> | null = null;
let authSettle: (() => void) | null = null;
const unauthorizedListeners = new Set<() => void>();
/** Notifies the auth layer when a settled session starts receiving 401 responses (e.g. expired Entra token). */
export function onUnauthorized(listener: () => void): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}
function notifyUnauthorized(): void {
  for (const fn of [...unauthorizedListeners]) {
    try {
      fn();
    } catch {
      // never break caller error handling
    }
  }
}
/** The auth layer starts its sign-in check: a 401 before `settleAuth` may be a read sent too early. */
export function beginAuthCheck(): void {
  if (authPending) return;
  authPending = true;
  principalResolved = false;
  authSettledP = new Promise<void>((r) => (authSettle = r));
}
/** The auth layer has chosen cookie or token (the provider is set or deliberately absent). */
export function settleAuth(): void {
  authPending = false;
  authSettle?.();
  authSettle = null;
}
function waitForAuthSettled(maxMs = 5000): Promise<void> {
  if (!authPending || !authSettledP) return Promise.resolve();
  let t: ReturnType<typeof setTimeout> | undefined;
  return Promise.race([
    authSettledP,
    new Promise<void>((resolve) => {
      t = setTimeout(resolve, maxMs);
    }),
  ]).finally(() => {
    if (t !== undefined) clearTimeout(t);
  });
}

async function headers(extra: Record<string, string>): Promise<Record<string, string>> {
  const h: Record<string, string> = { ...extra };
  if (tokenProvider) {
    const token = await tokenProvider();
    if (token) h.Authorization = `Bearer ${token}`;
  }
  return h;
}

/** True when requests carry a Microsoft token (Entra mode): a plain `<a href="/api/...">` then
 * reaches the server without identity and is refused (401), so `api-links.ts` fetches it. */
export function usesBearerToken(): boolean {
  return tokenProvider !== null;
}

/** A same-origin `/api/` file (a download, an original) fetched with this session's identity,
 * as the session owner (a plain link never carried View-As either). A refusal is an ApiError
 * (a 401 ends the session like any other settled read). */
export async function fetchApiFile(path: string, signal?: AbortSignal): Promise<Response> {
  if (authPending) await waitForAuthSettled(5000);
  const res = await fetch(path, { credentials: "same-origin", signal, headers: await headers({}) });
  if (res.status === 401 && !authPending) notifyUnauthorized();
  if (!res.ok) throw await apiErrorFrom(res);
  return res;
}

/** Headers for the session owner's own stream (never a view-as one): the Microsoft token
 * when Entra mode uses one, else just `extra` and the cookie. */
export function ownerStreamHeaders(extra: Record<string, string>): Promise<Record<string, string>> {
  return headers(extra);
}

/** The view-as header for a read while the owner views as someone; a write then is refused here. */
function viewAsHeader(path: string, method: string): Record<string, string> {
  const v = viewingAs();
  if (!v || ownPath(path)) return {};
  if (method !== "GET" && method !== "HEAD") throw new ApiError(403, "view_as_refused");
  return { [VIEW_AS_HEADER]: v.key };
}

/** The only bound on a request (owner 11-23: no limit on total time): a hung socket. A request
 * aborts only when NO bytes have arrived for this long, counted from the request, then from each
 * chunk of the answer; it fails as ApiError 504 "connection_stalled" (a plain notice with Retry),
 * never as an empty answer. */
export const IDLE_STALL_MS = 120_000;

/** `res` with its body watched: each chunk restarts the idle clock; a stall (the request was
 * aborted by the clock) errors the body as "connection_stalled". */
function watchBody(res: Response, restart: () => void, stop: () => void, wasStalled: () => boolean): Response {
  // Null-body statuses (204, 205, 304) cannot be passed to `new Response(stream, { status })`
  // in Chromium (throws TypeError even when fetch exposes a non-null empty ReadableStream).
  if (!res.body || res.status === 204 || res.status === 205 || res.status === 304) {
    stop();
    return res;
  }
  const reader = res.body.getReader();
  const watched = new ReadableStream<Uint8Array>({
    async pull(c) {
      try {
        const { done, value } = await reader.read();
        if (done) {
          stop();
          c.close();
          return;
        }
        restart();
        c.enqueue(value);
      } catch (e) {
        stop();
        c.error(wasStalled() ? new ApiError(504, "connection_stalled") : e);
      }
    },
    cancel(r) {
      stop();
      return reader.cancel(r);
    },
  });
  return new Response(watched, { status: res.status, statusText: res.statusText, headers: res.headers });
}

// Requests in flight (each `call` until its answer's headers): a read the page does not wait
// on (the sidebar's late counts and recent questions) starts once they are done, so it never
// queues beside the page's own reads on the server (measured on the private API: a page's
// read alone 0.50 s median, with the sidebar's Home and late reads beside it 0.94 s).
let callsOpen = 0;
// the same, without read-aheads (W5/W6: a page is complete when its own reads are answered)
let pageCallsOpen = 0;
const callListeners = new Set<() => void>();
/** Reads in flight that the page itself asked for (not read-aheads). */
export function pageReadsOpen(): number {
  return pageCallsOpen;
}
/** Calls `f` when the count of the page's own reads in flight changes; returns the unsubscribe. */
export function onPageReadsChange(f: () => void): () => void {
  callListeners.add(f);
  return () => void callListeners.delete(f);
}
const quietWaiters = new Set<() => void>();
function callEnded(ahead: boolean) {
  if (!ahead) {
    pageCallsOpen = Math.max(0, pageCallsOpen - 1);
    for (const f of [...callListeners]) f();
  }
  callsOpen = Math.max(0, callsOpen - 1);
  if (callsOpen === 0) for (const f of [...quietWaiters]) f();
}

/** Resolves once no request is in flight (looked at after the current render's effects have
 * sent theirs), or after `most` ms at the latest: for a read nobody on the page waits for. */
export function afterPageReads(most = 2500): Promise<void> {
  return new Promise<void>((done) => {
    let t: ReturnType<typeof setTimeout> | undefined;
    const finish = () => {
      quietWaiters.delete(finish);
      if (t !== undefined) clearTimeout(t);
      done();
    };
    setTimeout(() => {
      if (callsOpen === 0) return finish();
      quietWaiters.add(finish);
      t = setTimeout(finish, most);
    }, 0);
  });
}

async function call(path: string, init: RequestInit & { json?: unknown; ahead?: boolean; ifNoneMatch?: string } = {}): Promise<Response> {
  const { json, ahead, ifNoneMatch, ...rest } = init;
  const method = (rest.method ?? "GET").toUpperCase();
  if (method !== "GET") {
    const keepsReads = writeKeepsReads(path);
    if (!keepsReads) {
      autopilotLast = null;
      writesSent += 1;
      paneKept.clear();
      freshReads.clear();
      // Preserve etagCache + session ETags across writes: HTTP If-None-Match is server-validated,
      // so mutated resources return fresh 200 bodies while unaffected endpoints return 0-byte 304s.
      clearSessionFresh(undefined, false);
      insightsKept.clear();
      insightsPrefetched = null;
      askChatsKept.clear();
      askChatsPrefetchedAt.clear();
      recordAhead.clear();
    } else if (path === "/api/ask" || (path.startsWith("/api/ask/") && !path.startsWith("/api/ask/warm") && !path.startsWith("/api/ask/optionality"))) {
      askChatsKept.clear();
      askChatsPrefetchedAt.clear();
    }
    noteOwnWrite(path);
  }
  const as = viewAsHeader(path, method);
  // the caller's cancel, plus our own abort when nothing has arrived for IDLE_STALL_MS
  const ctl = new AbortController();
  const onCallerAbort = () => ctl.abort(rest.signal?.reason);
  if (rest.signal?.aborted) ctl.abort(rest.signal.reason);
  else rest.signal?.addEventListener("abort", onCallerAbort, { once: true });
  let stalled = false;
  let clock: ReturnType<typeof setTimeout> | undefined;
  // (the caller's abort stays linked after the answer: it still ends a body being read)
  const stop = () => clearTimeout(clock);
  const restart = () => {
    clearTimeout(clock);
    clock = setTimeout(() => {
      stalled = true;
      ctl.abort(new ApiError(504, "connection_stalled"));
    }, IDLE_STALL_MS);
  };
  restart();
  let res: Response;
  callsOpen += 1;
  // a read-ahead, or a re-read behind an answer already drawn (`quietly`), is not the page's own read
  const background = !!ahead || quiet();
  if (!background) {
    pageCallsOpen += 1;
    for (const f of [...callListeners]) f();
  }
  try {
    const send = async () =>
      fetch(path, {
        credentials: "same-origin",
        ...rest,
        signal: ctl.signal,
        headers: await headers({
          Accept: "application/json",
          ...(json !== undefined ? { "Content-Type": "application/json" } : {}),
          ...as,
          ...(ahead ? { "X-PLX-Ahead": "1" } : {}),
          ...(method === "GET" && ifNoneMatch ? { "If-None-Match": ifNoneMatch } : {}),
        }),
        body: json !== undefined ? JSON.stringify(json) : rest.body,
      });
    const tokenBefore = tokenProvider !== null;
    res = await send();
    if (res.status === 401 && method === "GET" && !tokenBefore && authPending && authSettledP) {
      await waitForAuthSettled(5000);
      if (tokenProvider) res = await send();   // sent too early for Microsoft mode: once more, with the token
    }
    if (res.status === 401 && !authPending && path.startsWith("/api/") && !path.startsWith("/api/auth/") && path !== "/api/me") {
      notifyUnauthorized();
    }
  } catch (e) {
    stop();
    // nothing arrived for IDLE_STALL_MS (not the caller's cancel): said plainly, never a hang
    if (stalled && !rest.signal?.aborted) throw new ApiError(504, "connection_stalled");
    throw e;
  } finally {
    callEnded(background);
  }
  restart();
  // the door value and any refused-session mark come before the body is used (`read-store.ts`)
  if (path.startsWith("/api/")) noteAnswerHeaders(res.headers);
  if (method !== "GET") noteOwnWrite(path); // a read that finished while the write was out may carry the older answer
  if (res.status === 304 && method === "GET" && ifNoneMatch) {
    stop();
    void res.body?.cancel?.().catch(() => undefined);
    return res;
  }
  const watched = watchBody(res, restart, stop, () => stalled && !rest.signal?.aborted);
  if (!res.ok) throw await apiErrorFrom(watched);
  return watched;
}

/** Shared JSON request helper backed by `call()` (View-As guard/header, Entra cold-load 401 retry,
 * idle stall guard, write invalidation, and `apiErrorFrom` incident IDs). */
export async function apiJson<T>(
  path: string,
  init: { method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE"; json?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  const res = await call(path, init);
  return (await res.json()) as T;
}

/** A read the shell and a page both ask for on a first visit (/api/me, /api/ops/status):
 * callers asking while it is under way share its one request (`shared`, as the Today lists
 * do); each caller's abort lets go of only its own wait. Asked after it answered, it is read
 * again. Other reads keep their caller's own request (a typed lookup aborts its own). */
function getShared<T>(path: string, signal?: AbortSignal): Promise<T> {
  // its own key: a Today list read by `getRead` polls until it is read, this answers at once
  return shared(`json ${readKey(path)}`, (s) => getJson<T>(path, s), signal);
}

// A record pane's reads (the door page, the evidence trail; ``reuse``): Home's pane is mounted again
// as the lists fill in (the first row picked from the first list that came, then the same
// row from the briefing), and a person clicks back and forth between rows; an answer read
// this recently is reused, the same as the autopilot area's (any write and a sign-out drop
// them, and a second ask while one is under way shares it).
export const PANE_REUSE_MS = 15_000;
const PANE_KEPT_MOST = 24;
const paneKept = new Map<string, { at: number; got: unknown }>();
onSessionReset(() => paneKept.clear());

// Short-lived in-memory GET cache + in-flight deduplication across route switches and concurrent
// components (Sidebar + Home + Assist + Insights). Scoped by `readKey(path)` (includes viewingAs),
// invalidated immediately on any non-GET write (`writesSent`) and on sign-out (`onSessionReset`),
// and never caches unsettled (`reading: true` / `stale_since`) responses.
const FRESH_KEPT_MOST = 128;
const freshReads = new Map<string, { at: number; ttl: number; got: unknown }>();
// In-memory ETag validator cache for conditional GET (`If-None-Match` -> 304 Not Modified, 0 wire bytes).
// Strictly scoped by `readKey(path)` (includes viewingAs), cleared on sign-out and non-GET writes,
// and never stores unsettled (`reading: true` / `stale_since`) responses. Disk-cache `no-store` stays intact.
const ETAG_KEPT_MOST = 128;
const etagCache = new Map<string, { etag: string; text: string; body: unknown; door: string | null }>();
const SESSION_CACHE_PREFIX = "plx.fresh-session.v1 ";
const SESSION_ETAG_PREFIX = "plx.etag-session.v1 ";
const SESSION_CACHE_MAX_CHARS = 256_000;
let freshFetchRef: unknown = null;
function syncFreshFetch(): void {
  const cur = typeof fetch === "function" ? fetch : null;
  if (freshFetchRef !== cur) {
    freshReads.clear();
    paneKept.clear();
    etagCache.clear();
    freshFetchRef = cur;
  }
}
function clearSessionFresh(except?: { principal: string }, includeEtags = true): void {
  if (typeof window === "undefined") return;
  try {
    for (let i = window.sessionStorage.length - 1; i >= 0; i--) {
      const k = window.sessionStorage.key(i);
      const isFresh = !!k?.startsWith(SESSION_CACHE_PREFIX);
      const isEtag = includeEtags && !!k?.startsWith(SESSION_ETAG_PREFIX);
      if (!isFresh && !isEtag) continue;
      let keep = false;
      if (except) {
        try {
          keep = (JSON.parse(window.sessionStorage.getItem(k!) ?? "null") as { principal?: unknown } | null)?.principal === except.principal;
        } catch {
          keep = false;
        }
      }
      if (!keep) window.sessionStorage.removeItem(k!);
    }
  } catch {
    // private window / quota
  }
}
function readSessionEtag(path: string): { etag: string; text: string; body: unknown; door: string | null } | undefined {
  if (typeof window === "undefined" || !bundlePrincipal) return undefined;
  try {
    const as = viewingAs()?.key ?? "";
    const raw = window.sessionStorage.getItem(`${SESSION_ETAG_PREFIX}${as} ${path}`);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw) as { principal?: unknown; as?: unknown; etag?: unknown; text?: unknown; door?: unknown } | null;
    if (!parsed || parsed.principal !== bundlePrincipal || parsed.as !== as || typeof parsed.etag !== "string" || typeof parsed.text !== "string") {
      return undefined;
    }
    const body = JSON.parse(parsed.text) as unknown;
    return { etag: parsed.etag, text: parsed.text, body, door: typeof parsed.door === "string" ? parsed.door : null };
  } catch {
    return undefined;
  }
}
function writeSessionEtag(path: string, etag: string, text: string, door: string | null): void {
  if (typeof window === "undefined" || !bundlePrincipal || text.length > SESSION_CACHE_MAX_CHARS) return;
  try {
    const as = viewingAs()?.key ?? "";
    const serialized = JSON.stringify({ principal: bundlePrincipal, as, etag, text, door });
    if (serialized.length <= SESSION_CACHE_MAX_CHARS) {
      window.sessionStorage.setItem(`${SESSION_ETAG_PREFIX}${as} ${path}`, serialized);
    }
  } catch {
    // private window / quota
  }
}
function readSessionFreshEntry<T>(path: string, ttlMs: number): { got: T; at: number } | undefined {
  if (typeof window === "undefined" || !bundlePrincipal) return undefined;
  try {
    const as = viewingAs()?.key ?? "";
    const raw = window.sessionStorage.getItem(`${SESSION_CACHE_PREFIX}${as} ${path}`);
    if (!raw) return undefined;
    const parsed = JSON.parse(raw) as { at?: unknown; principal?: unknown; as?: unknown; got?: unknown } | null;
    if (!parsed || parsed.principal !== bundlePrincipal || parsed.as !== as || typeof parsed.at !== "number" || Date.now() - parsed.at >= ttlMs || parsed.got === undefined) {
      return undefined;
    }
    return { got: parsed.got as T, at: parsed.at };
  } catch {
    return undefined;
  }
}
function readSessionFresh<T>(path: string, ttlMs: number): T | undefined {
  return readSessionFreshEntry<T>(path, ttlMs)?.got;
}
function writeSessionFresh(path: string, got: unknown): void {
  if (typeof window === "undefined" || !bundlePrincipal || !isSettledAnswer(got)) return;
  try {
    const as = viewingAs()?.key ?? "";
    const text = JSON.stringify({ at: Date.now(), principal: bundlePrincipal, as, got });
    if (text.length <= SESSION_CACHE_MAX_CHARS) window.sessionStorage.setItem(`${SESSION_CACHE_PREFIX}${as} ${path}`, text);
  } catch {
    // private window / quota
  }
}
onSessionReset(() => {
  freshReads.clear();
  etagCache.clear();
  clearSessionFresh();
});

export function peekFresh<T>(path: string): T | undefined {
  syncFreshFetch();
  const key = readKey(path);
  const hit = freshReads.get(key);
  if (!hit) return undefined;
  if (Date.now() - hit.at >= hit.ttl) {
    freshReads.delete(key);
    return undefined;
  }
  return hit.got as T;
}

/** Synchronous principal-scoped peek into sessionStorage (also warms in-memory freshReads on hit). */
export function peekSessionFresh<T>(path: string, ttlMs = 120_000): T | undefined {
  const mem = peekFresh<T>(path);
  if (mem !== undefined) return mem;
  if (isSsrHydratingInBrowser()) return undefined;
  const entry = readSessionFreshEntry<T>(path, ttlMs);
  if (!entry) return undefined;
  seedFresh(path, entry.got, Math.max(1000, ttlMs - (Date.now() - entry.at)), entry.at);
  return entry.got;
}

let shellHydrated = false;
export function markShellHydrated(): void {
  shellHydrated = true;
}

export function isSsrHydratingInBrowser(): boolean {
  return !shellHydrated && typeof document !== "undefined" && document.documentElement.hasAttribute("data-os");
}

export function peekPane<T>(path: string): T | undefined {
  syncFreshFetch();
  const key = `pane ${readKey(path)}`;
  const hit = paneKept.get(key);
  if (!hit) return undefined;
  if (Date.now() - hit.at >= PANE_REUSE_MS) {
    paneKept.delete(key);
    return undefined;
  }
  return hit.got as T;
}

registerFreshPeeker((path: string, opts?: { allowSessionStorage?: boolean }) => {
  syncFreshFetch();
  const key = readKey(path);
  const hit = freshReads.get(key);
  if (hit && Date.now() - hit.at < hit.ttl) {
    return { value: hit.got, at: hit.at, fresh: true };
  }
  const paneHit = paneKept.get(`pane ${key}`);
  if (paneHit && Date.now() - paneHit.at < PANE_REUSE_MS) {
    return { value: paneHit.got, at: paneHit.at, fresh: true };
  }
  if (opts?.allowSessionStorage === false || isSsrHydratingInBrowser()) return null;
  const entry = readSessionFreshEntry<unknown>(path, 120_000);
  if (entry) {
    const age = Date.now() - entry.at;
    seedFresh(path, entry.got, Math.max(1000, 120_000 - age), entry.at);
    return { value: entry.got, at: entry.at, fresh: age < 30_000 };
  }
  return null;
});

function seedFresh(path: string, got: unknown, ttlMs: number, at = Date.now()): void {
  syncFreshFetch();
  if (!isSettledAnswer(got)) return;
  const key = readKey(path);
  freshReads.delete(key);
  freshReads.set(key, { at, ttl: ttlMs, got });
  while (freshReads.size > FRESH_KEPT_MOST) {
    const first = freshReads.keys().next().value;
    if (first === undefined) break;
    freshReads.delete(first);
  }
}

function hasSessionFreshCandidate(path: string): boolean {
  if (typeof window === "undefined") return false;
  try {
    const as = viewingAs()?.key ?? "";
    return window.sessionStorage.getItem(`${SESSION_CACHE_PREFIX}${as} ${path}`) !== null;
  } catch {
    return false;
  }
}

function getSessionFresh<T>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const key = readKey(path);
  const hit = freshReads.get(key);
  if (hit && Date.now() - hit.at < hit.ttl) return Promise.resolve(hit.got as T);
  const storedNow = readSessionFreshEntry<T>(path, ttlMs);
  if (storedNow !== undefined) {
    seedFresh(path, storedNow.got, Math.max(1000, ttlMs - (Date.now() - storedNow.at)), storedNow.at);
    return Promise.resolve(storedNow.got);
  }
  const run = async (): Promise<T> => {
    if (!bundlePrincipal && !principalResolved && hasSessionFreshCandidate(path)) {
      await waitForPrincipal(signal);
    }
    const stored = readSessionFreshEntry<T>(path, ttlMs);
    if (stored !== undefined) {
      seedFresh(path, stored.got, Math.max(1000, ttlMs - (Date.now() - stored.at)), stored.at);
      return stored.got;
    }
    const before = writesSent;
    const read = shared(`fresh ${key}`, (s) => getJson<T>(path, s, ahead), signal);
    read.then(
      (got) => {
        if (writesSent !== before) return;
        seedFresh(path, got, ttlMs);
        writeSessionFresh(path, got);
      },
      () => undefined,
    );
    return read;
  };
  return run();
}

function getSessionFreshRead<T extends { reading?: boolean | null }>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  if (!bundleMayAnswer(path)) {
    const key = readKey(path);
    const hit = freshReads.get(key);
    if (hit && Date.now() - hit.at < hit.ttl) return Promise.resolve(hit.got as T);
    const storedNow = readSessionFreshEntry<T>(path, ttlMs);
    if (storedNow !== undefined) {
      seedFresh(path, storedNow.got, Math.max(1000, ttlMs - (Date.now() - storedNow.at)), storedNow.at);
      return Promise.resolve(storedNow.got);
    }
  }
  return shared(`sfr ${readKey(path)}`, async (sharedSignal) => {
    if (!bundleMayAnswer(path) && !bundlePrincipal && !principalResolved && hasSessionFreshCandidate(path)) {
      await waitForPrincipal(sharedSignal);
      const stored = readSessionFreshEntry<T>(path, ttlMs);
      if (stored !== undefined) {
        seedFresh(path, stored.got, Math.max(1000, ttlMs - (Date.now() - stored.at)), stored.at);
        return stored.got;
      }
    }
    const before = writesSent;
    const read = getRead<T>(path, sharedSignal, ahead);
    read.then(
      (got) => {
        if (writesSent !== before || got?.reading) return;
        seedFresh(path, got, ttlMs);
        writeSessionFresh(path, got);
      },
      () => undefined,
    );
    return read;
  }, signal);
}

function getFresh<T>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const key = readKey(path);
  const hit = freshReads.get(key);
  if (hit && Date.now() - hit.at < hit.ttl) return Promise.resolve(hit.got as T);
  const before = writesSent;
  const read = shared(`fresh ${key}`, (s) => getJson<T>(path, s, ahead), signal);
  read.then(
    (got) => {
      if (writesSent !== before) return;
      seedFresh(path, got, ttlMs);
    },
    () => undefined,
  );
  return read;
}

function getFreshRead<T extends { reading?: boolean | null }>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  if (!bundleMayAnswer(path)) {
    const key = readKey(path);
    const hit = freshReads.get(key);
    if (hit && Date.now() - hit.at < hit.ttl) return Promise.resolve(hit.got as T);
  }
  const before = writesSent;
  const read = getRead<T>(path, signal, ahead);
  read.then(
    (got) => {
      if (writesSent !== before || got?.reading) return;
      seedFresh(path, got, ttlMs);
    },
    () => undefined,
  );
  return read;
}

function getPaneRead<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const key = `pane ${readKey(path)}`;
  const hit = paneKept.get(key);
  if (hit && Date.now() - hit.at < PANE_REUSE_MS) return Promise.resolve(hit.got as T);
  const before = writesSent;
  const read = shared(key, (s) => getJson<T>(path, s, ahead), signal);
  read.then(
    (got) => {
      if (writesSent !== before) return;   // read across a write: never kept
      // a stale or still-reading answer is asked for again soon: never reused
      if (!isSettledAnswer(got)) return;
      paneKept.delete(key);
      paneKept.set(key, { at: Date.now(), got });
      while (paneKept.size > PANE_KEPT_MOST) paneKept.delete(paneKept.keys().next().value as string);
    },
    () => undefined,
  );
  return read;
}

function recordEtagEntry(path: string, etag: string, text: string, body: unknown, door: string | null): void {
  if (!path.startsWith("/api/") || !etag || !isSettledAnswer(body)) return;
  const etagKey = readKey(path);
  etagCache.delete(etagKey);
  etagCache.set(etagKey, { etag, text, body, door });
  while (etagCache.size > ETAG_KEPT_MOST) {
    const first = etagCache.keys().next().value;
    if (first === undefined) break;
    etagCache.delete(first);
  }
  writeSessionEtag(path, etag, text, door);
}

function noteEarlyAnswer(path: string, got: EarlyAnswer, began: number): void {
  if (got.door || got.session) {
    const h = new Headers();
    if (got.door) h.set(DOOR_HEADER, got.door);
    if (got.session) h.set(SESSION_HEADER, got.session);
    noteAnswerHeaders(h);
  }
  if (began !== writeEpoch() || got.body === undefined) return;
  const text = typeof got.text === "string" ? got.text : undefined;
  const door = typeof got.door === "string" ? got.door : null;
  if (text !== undefined) {
    rememberAnswer(path, text, door, got.body);
    if (typeof got.etag === "string" && got.etag) {
      recordEtagEntry(path, got.etag, text, got.body, door);
    }
  }
}

async function fetchJson<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const etagKey = path.startsWith("/api/") ? readKey(path) : null;
  let cachedEtag = etagKey ? etagCache.get(etagKey) : undefined;
  if (!cachedEtag && etagKey) {
    const fromSession = readSessionEtag(path);
    if (fromSession) {
      etagCache.set(etagKey, fromSession);
      cachedEtag = fromSession;
    }
  }
  let res: Response;
  const began = writeEpoch();
  try {
    res = await call(path, { signal, ahead, ifNoneMatch: cachedEtag?.etag });
  } catch (e) {
    if (e instanceof ApiError && e.status === 404) {
      if (etagKey) etagCache.delete(etagKey);
      forgetAnswer(path); // a kept answer for a record that is gone
    }
    throw e;
  }
  if (res.status === 304 && cachedEtag) {
    const freshDoor = res.headers.get(DOOR_HEADER) ?? cachedEtag.door;
    if (began === writeEpoch()) rememberAnswer(path, cachedEtag.text, freshDoor, cachedEtag.body);
    return cachedEtag.body as T;
  }
  const text = await res.text();
  const body = JSON.parse(text) as T;
  const door = res.headers.get(DOOR_HEADER);
  if (began === writeEpoch()) {
    rememberAnswer(path, text, door, body); // not an answer read before a change of yours
    const etag = res.headers.get("etag");
    if (etagKey && etag && isSettledAnswer(body)) {
      recordEtagEntry(path, etag, text, body, door);
    }
  }
  return body;
}

async function getJson<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  // the head script read it with the cookie alone (cookie mode, the reader's own view): its
  // answer stands in once; a refused or failed early read is read again through `call`
  if (!ahead && !tokenProvider && !viewingAs()) {
    const early = takeEarly(`r:${path}`, signal);
    if (early) {
      const began = writeEpoch();
      pageCallsOpen += 1;
      for (const f of [...callListeners]) f();
      let got: EarlyAnswer | null = null;
      try {
        got = await early;
      } finally {
        pageCallsOpen = Math.max(0, pageCallsOpen - 1);
        for (const f of [...callListeners]) f();
      }
      if (got?.ok && got.body !== undefined) {
        noteEarlyAnswer(path, got, began);
        return got.body as T;
      }
    }
  }
  // Single-flight deduplication for concurrent identical GETs across panels, tabs, and prefetches.
  // Typed autocomplete lookups (`/api/suggest`) keep their caller's direct AbortSignal.
  if (path.startsWith("/api/") && !path.startsWith("/api/suggest")) {
    return shared(`get ${readKey(path)}`, (s) => fetchJson<T>(path, s, ahead), signal);
  }
  return fetchJson<T>(path, signal, ahead);
}

/** One GET of an API path, as the page's own read of it (the route table's loader: read-ahead, warm-up).
 * The answer is exactly what the path sends; `ahead` marks a read nobody is waiting on. */
export function readPath<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  return getJson<T>(path, signal, ahead);
}

/** How often a Today list still being read for the first time is asked for again, and for how long at most. */
export const READING_POLL_MS = 1500;
export const READING_MOST_MS = 300_000;

/** The wait before asking again: short at first (a cold page often fills in a second or two),
 * growing to READING_POLL_MS, to twice that once the read has gone on for a while, and to four
 * times that once it has gone on for half a minute: a read that long is slow on the server, and
 * asking every few seconds only kept the screen's requests going (11-22: Home's record pane
 * re-asked every ~2.5 s for a read that did not finish, so Home never finished loading). */
export function readingDelay(attempt: number, waited: number): number {
  const cap = waited > READING_POLL_MS * 20 ? READING_POLL_MS * 4
    : waited > READING_POLL_MS * 5 ? READING_POLL_MS * 2 : READING_POLL_MS;
  return Math.min(cap, Math.round(500 * 1.7 ** attempt));
}

/** Waits `ms`, or until the tab is shown again when it is hidden (a hidden tab asks nothing). */
function pause(ms: number, signal?: AbortSignal): Promise<void> {
  return new Promise<void>((done, fail) => {
    if (signal?.aborted) {
      fail(signal.reason ?? new DOMException("aborted", "AbortError"));
      return;
    }
    let t: ReturnType<typeof setTimeout> | undefined;
    const hidden = () => typeof document !== "undefined" && document.visibilityState === "hidden";
    const finish = () => {
      clearTimeout(t);
      signal?.removeEventListener("abort", stop);
      if (typeof document !== "undefined") document.removeEventListener("visibilitychange", seen);
    };
    const stop = () => {
      finish();
      fail(signal?.reason ?? new DOMException("aborted", "AbortError"));
    };
    const seen = () => {
      if (hidden()) return;
      finish();
      done();
    };
    t = setTimeout(() => {
      if (hidden()) {
        document.addEventListener("visibilitychange", seen);
        return;
      }
      finish();
      done();
    }, ms);
    signal?.addEventListener("abort", stop, { once: true });
  });
}

/** One request in flight per read: callers asking for the same read while it is under way
 * (the shell and the page, a remount) share it. Each caller's abort lets go of only its own
 * wait; the shared request stops when the last caller has gone. */
const inflight = new Map<string, { result: Promise<unknown>; ctl: AbortController; users: number }>();

// A read under way belongs to the person who started it: sign-out or another sign-in stops it,
// so a later caller (the next person, a hover read-ahead) never joins it and gets its answer.
// A moved permission door (or a refused-session header) for the same person only lets go of
// them: a later caller starts a fresh read, and the reads under way finish with the answer the
// server gave under the door it holds now. Aborting them failed the very read that brought the
// new door (12-05: a chat that had just finished said "couldn't be opened" on the first click,
// its thread and the chat list both aborted mid-body; a reload opened it).
onSessionReset((reason) => {
  const under = [...inflight.values()];
  inflight.clear();
  if (reason === "reads") return;
  for (const e of under) e.ctl.abort();
});

function shared<T>(key: string, run: (signal: AbortSignal) => Promise<T>, signal?: AbortSignal): Promise<T> {
  if (signal?.aborted) return Promise.reject(signal.reason ?? new DOMException("aborted", "AbortError"));
  let entry = inflight.get(key);
  if (!entry) {
    const ctl = new AbortController();
    const made = { result: run(ctl.signal) as Promise<unknown>, ctl, users: 0 };
    const gone = () => {
      if (inflight.get(key) === made) inflight.delete(key);
    };
    made.result.then(gone, gone);
    inflight.set(key, made);
    entry = made;
  }
  const e = entry;
  e.users += 1;
  return new Promise<T>((resolve, reject) => {
    let left = false;
    const leave = () => {
      if (left) return;
      left = true;
      signal?.removeEventListener("abort", onAbort);
      e.users -= 1;
      if (e.users === 0 && inflight.get(key) === e) {
        inflight.delete(key);
        e.ctl.abort();
      }
    };
    const onAbort = () => {
      leave();
      reject(signal?.reason ?? new DOMException("aborted", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    e.result.then(
      (v) => {
        leave();
        resolve(v as T);
      },
      (err) => {
        leave();
        reject(err);
      },
    );
  });
}

/** Whose read a path is: the same path read while viewing as someone is a different read. */
function readKey(path: string): string {
  return `${viewingAs()?.key ?? ""} ${path}`;
}

/** A Today list (Home, the late list, the briefing, the suggestions, the replies) or a record's page: the server answers
 * at once with `reading: true` (nothing in it) while its first read for you goes on; ask again until
 * the page is there, so the screens that are ready show while the rest fill in. Still reading after
 * READING_MOST_MS: the calm "busy" notice, never the empty placeholder. */
export function getRead<T extends { reading?: boolean | null }>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  return shared(readKey(path), (s) => pollRead<T>(path, s, ahead), signal);
}

async function pollRead<T extends { reading?: boolean | null }>(path: string, signal: AbortSignal, ahead = false): Promise<T> {
  const background = ahead || quiet();
  const start = Date.now();
  const until = start + READING_MOST_MS;
  for (let attempt = 0; ; attempt++) {
    if (signal.aborted) throw signal.reason ?? new DOMException("aborted", "AbortError");
    // Home's first reads come in one answer (startHomeBundle); a part that is still being
    // read, or no bundle, goes on to the part's own request below
    // (awaited only for a bundled read: an await here would end `quietly`'s scope before the
    // request is sent, and a re-read behind a drawn answer would count as the page's own read)
    const bundled = attempt === 0 && bundleMayAnswer(path) ? await bundlePart<T>(path, signal) : null;
    if (bundled && !bundled.reading) return bundled;
    const got = await (background && !ahead ? quietly(() => getJson<T>(path, signal, false)) : getJson<T>(path, signal, ahead));
    if (!got.reading || ahead) return got;
    const now = Date.now();
    if (now >= until) throw new ApiError(503, "busy");
    await pause(Math.min(readingDelay(attempt, now - start), until - now), signal);
  }
}

// ---- Home's one-round-trip bundle (/api/home/bundle) ------------------------------------
// Home asks for seven reads at once; the server composes them from the same kept pages, each
// with its own status. The Home page starts the bundle once (`startHomeBundle`); the reads it
// lists are then answered from it instead of seven requests. The last bundle is kept in this
// tab (sessionStorage, dropped on sign-out and per view-as) and shown at once; when the fresh
// bundle arrives each read is answered again from it (`onHomeBundleFresh`).

const BUNDLE_PARTS: Record<string, string> = {
  "/api/home": "home",
  "/api/sidebar": "sidebar",
  "/api/briefing?pages=true": "briefing",
  "/api/late?offset=0&limit=100": "late",
  "/api/suggestions": "suggestions",
  "/api/replies": "replies",
  "/api/approvals": "approvals",
};
interface BundlePart {
  status: number;
  body: unknown;
}
type Bundle = Record<string, BundlePart>;
const BUNDLE_KEY = "plx.home-bundle";
/** How long a kept bundle may be shown before the fresh one arrives. */
export const BUNDLE_KEPT_MS = 30 * 60 * 1000;
const BUNDLE_KEPT_MOST_CHARS = 1_500_000;

let bundleFresh: Promise<Bundle | null> | null = null;
let bundleKept: Bundle | null = null;
// per part: whether the kept or the fresh answer was last handed out ("fresh": later asks read as usual)
const bundleGiven = new Map<string, "kept" | "fresh">();
const bundleListeners = new Set<() => void>();
onSessionReset(() => {
  bundleFresh = null;
  bundleKept = null;
  bundleGiven.clear();
  if (typeof window !== "undefined") clearKeptBundles();
});

function bundleStorageKey(): string {
  return `${BUNDLE_KEY} ${viewingAs()?.key ?? ""}`;
}

// Whose bundle is kept: the signed-in principal (`me.principal`, set by the auth layer once it is
// known). A kept bundle names the principal and the view-as target it was read for and is never
// shown, nor written, for any other; with no principal known nothing is shown or kept.
let bundlePrincipal: string | null = null;
let principalResolved = false;
const principalWaiters = new Set<() => void>();
function notifyPrincipalWaiters(): void {
  principalResolved = true;
  for (const fn of [...principalWaiters]) fn();
  principalWaiters.clear();
}
function waitForPrincipal(signal?: AbortSignal): Promise<void> {
  if (bundlePrincipal !== null || principalResolved) return Promise.resolve();
  return new Promise<void>((resolve, reject) => {
    if (signal?.aborted) return reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
    let t: ReturnType<typeof setTimeout> | undefined;
    const done = () => {
      if (t !== undefined) clearTimeout(t);
      principalWaiters.delete(done);
      signal?.removeEventListener("abort", onAbort);
      resolve();
    };
    const onAbort = () => {
      if (t !== undefined) clearTimeout(t);
      principalWaiters.delete(done);
      reject(signal?.reason ?? new DOMException("Aborted", "AbortError"));
    };
    principalWaiters.add(done);
    signal?.addEventListener("abort", onAbort, { once: true });
    t = setTimeout(done, 400);
  });
}
function clearKeptBundles(except?: { principal: string }): void {
  try {
    for (let i = window.sessionStorage.length - 1; i >= 0; i--) {
      const k = window.sessionStorage.key(i);
      if (!k?.startsWith(BUNDLE_KEY)) continue;
      let keep = false;
      if (except) {
        try {
          keep = (JSON.parse(window.sessionStorage.getItem(k) ?? "null") as { principal?: unknown } | null)?.principal === except.principal;
        } catch {
          keep = false;
        }
      }
      if (!keep) window.sessionStorage.removeItem(k);
    }
  } catch {
    // no storage: nothing was kept
  }
}
/** The auth layer says who is signed in (null: nobody / unknown). Anything kept for another
 * person, or for nobody, is dropped at once. */
export function setBundlePrincipal(principal: string | null): void {
  const was = bundlePrincipal;
  bundlePrincipal = principal;
  // first known principal (null -> P): the bundle asked before it was known was the session's own
  // and stays; every other change drops it
  if (was !== principal && !(was === null && principal !== null)) {
    const under = [...inflight.values()];
    inflight.clear();
    for (const e of under) e.ctl.abort();
    bundleFresh = null;
    bundleKept = null;
    bundleGiven.clear();
    freshReads.clear();
    paneKept.clear();
    etagCache.clear();
    insightsKept.clear();
    insightsPrefetched = null;
    askChatsKept.clear();
    askChatsPrefetchedAt.clear();
  }
  if (typeof window !== "undefined") {
    clearKeptBundles(principal ? { principal } : undefined);
    clearSessionFresh(principal ? { principal } : undefined);
    if (principal && was === null) {
      // Persist ETags captured from early reads before /api/me resolved so reloads get 0-byte 304s.
      const prefix = `${viewingAs()?.key ?? ""} `;
      for (const [k, entry] of etagCache) {
        if (k.startsWith(prefix)) {
          writeSessionEtag(k.slice(prefix.length), entry.etag, entry.text, entry.door);
        }
      }
    }
  }
  notifyPrincipalWaiters();
}

function readKeptBundle(now = Date.now()): Bundle | null {
  try {
    if (!bundlePrincipal) return null;
    const kept = JSON.parse(window.sessionStorage.getItem(bundleStorageKey()) ?? "null") as { at?: unknown; principal?: unknown; as?: unknown; parts?: Bundle } | null;
    if (!kept || kept.principal !== bundlePrincipal || kept.as !== (viewingAs()?.key ?? "") || typeof kept.at !== "number" || now - kept.at > BUNDLE_KEPT_MS || !kept.parts || typeof kept.parts !== "object") return null;
    return kept.parts;
  } catch {
    return null;
  }
}

function keepBundle(parts: Bundle): void {
  // only what was read: an error or a part still being read is never shown from a kept bundle
  const ok: Bundle = {};
  for (const [name, part] of Object.entries(parts)) {
    if (part?.status === 200 && !(part.body as { reading?: boolean | null } | null)?.reading) ok[name] = part;
  }
  if (!bundlePrincipal) return;
  try {
    const text = JSON.stringify({ at: Date.now(), principal: bundlePrincipal, as: viewingAs()?.key ?? "", parts: ok });
    if (text.length <= BUNDLE_KEPT_MOST_CHARS) window.sessionStorage.setItem(bundleStorageKey(), text);
    else window.sessionStorage.removeItem(bundleStorageKey());
  } catch {
    // no storage (a private window, a full quota): the bundle is just not kept
  }
}

/** Read Home's seven first reads in one request (once per page load; a second call does
 * nothing). Call before the reads are asked for. A failed bundle changes nothing: each read
 * is then made on its own. */
export function startHomeBundle(): void {
  if (bundleFresh || typeof window === "undefined") return;
  bundleKept = readKeptBundle();
  bundleGiven.clear();
  // who and as whom this request was made: its answer is stored or shown only while that is still so
  const askedBy = bundlePrincipal;
  const askedAs = viewingAs()?.key ?? "";
  bundleFresh = getJson<{ parts?: Bundle }>("/api/home/bundle").then(
    (got) => {
      const parts = got?.parts && typeof got.parts === "object" ? got.parts : null;
      if ((askedBy !== null && askedBy !== bundlePrincipal) || askedAs !== (viewingAs()?.key ?? "")) return null;
      if (parts) {
        keepBundle(parts);
        // reads answered from the kept bundle are answered again from this one
        if ([...bundleGiven.values()].includes("kept")) for (const f of [...bundleListeners]) f();
      }
      return parts;
    },
    () => null,
  );
}

/** Calls `f` once the fresh bundle arrives after a read was answered from the kept one;
 * returns the unsubscribe. */
export function onHomeBundleFresh(f: () => void): () => void {
  bundleListeners.add(f);
  return () => void bundleListeners.delete(f);
}

/** Whether the bundle may still answer `path` (a bundle is under way and has not already given this read its fresh part). Checked
 * without waiting, so a read the bundle will not answer is sent in the caller's own turn. */
function bundleMayAnswer(path: string): boolean {
  const name = BUNDLE_PARTS[path];
  return !!name && !!bundleFresh && bundleGiven.get(name) !== "fresh";
}

/** The bundle's part for `path` as that read's own answer (a refused part throws what its own
 * request would: same status and code), or null when the read is made on its own. */
async function bundlePart<T>(path: string, signal: AbortSignal): Promise<T | null> {
  const name = BUNDLE_PARTS[path];
  const fresh = bundleFresh;
  if (!name || !fresh) return null;
  const given = bundleGiven.get(name);
  if (given === "fresh") return null;
  let part: BundlePart | undefined;
  if (!given && bundleKept?.[name]) {
    part = bundleKept[name];
    bundleGiven.set(name, "kept");
  } else {
    const parts = await new Promise<Bundle | null>((resolve, reject) => {
      if (signal.aborted) return reject(new DOMException("Aborted", "AbortError"));
      signal.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")), { once: true });
      fresh.then(resolve, reject);
    });
    if (bundleFresh !== fresh) return null;
    part = parts?.[name];
    if (!part) return null;
    bundleGiven.set(name, "fresh");
  }
  if (part.status === 200) return part.body as T;
  const err = (part.body as { error?: { code?: unknown; message?: unknown } } | null)?.error;
  const message = typeof err?.message === "string" ? err.message : undefined;
  throw new ApiError(part.status, typeof err?.code === "string" ? err.code : `http_${part.status}`, incidentOf(message), message?.slice(0, 600));
}

/** An answer the page's head script read before the app loaded (EARLY_READS_SCRIPT). */
interface EarlyAnswer {
  ok: boolean;
  status: number;
  body?: unknown;
  text?: string;
  etag?: string | null;
  door?: string | null;
  session?: string | null;
}

/** How long after the head script read it an early answer may stand in for a read. */
export const EARLY_MOST_MS = 10_000;

/** The head script's read of `name`, once (a second ask reads again), while it is young; null
 * when there is none. A failed or refused early read is never the answer: the caller reads
 * again through `call` (its own errors, timeout and sign-in handling). */
function takeEarly(name: string, signal?: AbortSignal): Promise<EarlyAnswer> | null {
  if (typeof window === "undefined") return null;
  const early = (window as unknown as { __plxEarly?: { at?: number } & Record<string, Promise<EarlyAnswer> | number | undefined> }).__plxEarly;
  const read = early?.[name] as Promise<EarlyAnswer> | undefined;
  if (!early || !read || typeof read.then !== "function") return null;
  delete early[name];
  if (typeof early.at !== "number" || Date.now() - early.at > EARLY_MOST_MS) return null;
  if (!signal) return read;
  // the caller's cancel ends its wait (the read itself is already sent); if this caller aborts
  // before the early response settles (e.g. Sidebar unmounting/re-running while Home is about to
  // mount), put the in-flight promise back so the next caller reuses it instead of double-fetching
  let settled = false;
  return new Promise<EarlyAnswer>((resolve, reject) => {
    const abort = () => {
      if (!settled) {
        const cur = (window as unknown as { __plxEarly?: Record<string, unknown> }).__plxEarly;
        if (cur && cur === (early as unknown) && !(name in cur)) cur[name] = read;
      }
      reject(new DOMException("Aborted", "AbortError"));
    };
    if (signal.aborted) return abort();
    signal.addEventListener("abort", abort, { once: true });
    read.then((a) => {
      settled = true;
      signal.removeEventListener("abort", abort);
      resolve(a);
    }, (err) => {
      settled = true;
      signal.removeEventListener("abort", abort);
      reject(err);
    });
  });
}
onSessionReset(() => {
  if (typeof window !== "undefined") delete (window as unknown as { __plxEarly?: unknown }).__plxEarly;
});

export async function getAuthConfig(signal?: AbortSignal): Promise<AuthConfig> {
  const began = writeEpoch();
  const early = await takeEarly("config", signal);
  if (early?.ok && early.body && typeof early.body === "object") {
    noteEarlyAnswer("/api/auth/config", early, began);
    return early.body as AuthConfig;
  }
  return getJson<AuthConfig>("/api/auth/config", signal);
}

export async function getMe(signal?: AbortSignal): Promise<Me> {
  // the head script read it with the session cookie alone: the answer only while no
  // Microsoft token is sent (Entra mode reads it again with the token)
  const began = writeEpoch();
  const early = tokenProvider ? (takeEarly("me"), null) : await takeEarly("me", signal);
  if (early?.ok && early.body && typeof early.body === "object") {
    noteEarlyAnswer("/api/me", early, began);
    return early.body as Me;
  }
  return getShared<Me>("/api/me", signal);
}

/** Whom the owner may view as (the owner only). */
export function getViewAsPeople(signal?: AbortSignal): Promise<ViewAsPeople> {
  return getJson<ViewAsPeople>("/api/view-as/people", signal);
}

/** Audit the owner starting or stopping a view as someone; never blocks the switch. */
export async function markViewAs(event: "start" | "stop", key: string): Promise<void> {
  await call(`/api/view-as/${event}`, { method: "POST", json: { key } }).catch(() => undefined);
}

export async function devLogin(ticket?: string): Promise<DevLoginResponse> {
  const t = ticket?.trim();
  return (await (await call("/api/auth/dev-login", { method: "POST", json: t ? { ticket: t } : {} })).json()) as DevLoginResponse;
}

export async function logout(): Promise<void> {
  const was = viewingAs();
  setViewingAs(null);
  if (was) await markViewAs("stop", was.key);
  // Throws when the server could not end the session (the cookie may still be valid); a
  // session that is already gone (401) is signed out all the same.
  await call("/api/auth/logout", { method: "POST" }).catch((e) => {
    if (e instanceof ApiError && e.status === 401) return;
    throw e;
  });
}

/** One operator freshness target from the public health route (operating/ops_health.py). */
export interface OpsCheck {
  name: string;
  value: number | boolean | null;
  target: number;
  unit: string;
  state: "ok" | "breach" | "unknown";
  detail: string;
}

export interface OpsHealth {
  status: "ok" | "breach";
  checked_at: string;
  breaches: string[];
  checks: OpsCheck[];
}

/** The API's liveness and, on a served state dir, its freshness targets (public, no reader). */
export async function getOpsHealth(signal?: AbortSignal): Promise<OpsHealth | null> {
  const body = await getJson<{ status: string; ops?: OpsHealth | null }>("/api/health", signal);
  return body.ops ?? null;
}

/** One reliability incident (operating/ops_alarms.py): shown in the app until it recovers, and mailed by
 * level when ops mail is on (operating/ops_notify.py). A paused one is stopped on purpose until `paused.until`. */
export interface OpsIncident {
  key: string;
  line: string;
  opened_at: string;
  last_seen_at?: string;
  closed_at?: string;
  level?: "info" | "warning" | "high" | "critical";
  paused?: { until: string; why: string };
  /** Already owned (deploy/ops/known-alarms.json): who has it, why, and the date it opens again if not closed. */
  known?: { owner: string; why: string; until: string; needs_action?: boolean };
}

/** Whether the alarms mail anyone (off until the host config names a sender), and why not. */
export interface OpsNotify {
  sending: boolean;
  why_not?: string | null;
  recipients?: number;
  heartbeat_on?: string | null;
  pending?: number;
}

export interface OpsAlarms {
  configured: boolean;
  running: boolean;
  checked_at?: string | null;
  every_minutes?: number;
  open: OpsIncident[];
  paused?: OpsIncident[];
  /** Open alarms that a named owner already has, with the reason and a date (not counted as needing attention). */
  known?: OpsIncident[];
  /** A planned maintenance window (operating/ops_alarms_pauses.py): what it stops is paused until `until`;
   * `overrun` once that has passed (then it pages), `unreadable` for a marker nobody can read. */
  maintenance?: { state: "in_window" | "overrun" | "unreadable"; reason?: string; until?: string } | null;
  recovered: OpsIncident[];
  notify?: OpsNotify | null;
  checks: (OpsCheck & { line?: string })[];
  queue?: OpsQueue | null;
  /** Where the model money went (operating/ops_alarms_spend.py), from the usage meter. */
  spend?: OpsSpend | null;
}

/** Model spend per job (the systemd unit or login that started the call), last `hours` hours, API-price dollars. */
export interface OpsSpend {
  status: "ok" | "unknown";
  reason?: string;
  as_of?: string | null;
  hours?: number;
  total_usd?: number;
  jobs: { source: string; caller: string; model: string; requests: number; usd: number }[];
  hourly: { hour: string; usd: number; by_source: Record<string, number> }[];
  spikes?: { source: string; hour: string; usd: number; usual_usd: number }[];
  unreadable_lines?: number;
}

/** The host job queue's last snapshot (operating/jobq/status.py): written by its worker every pass. */
export interface OpsQueue {
  configured: boolean;
  fresh: boolean;
  written_at?: string | null;
  age_s?: number;
  queued?: number;
  depth?: Record<string, number>;
  last_hour?: Record<string, number>;
  memory?: { available_mb: number | null; promised_mb: number; floor_mb: number; headroom_mb: number | null };
  running?: { id: number; class: string; unit?: string | null; label?: string | null; state: string; mem_mb: number; current_mb?: number | null; running_s?: number | null; waited_s?: number | null }[];
  waiting?: { id: number; class: string; label?: string | null; waiting_s: number; not_before_s?: number; refusals: number; last_refusal?: string | null }[];
  dead?: { id: number; class: string; attempts: number; result?: string | null; last_error?: string | null; finished_at?: string | null }[];
  unmanaged?: { class: string; unit: string; mem_mb: number; current_mb?: number | null }[];
  events?: { topic: string; state: string; n: number; oldest_s?: number | null }[];
}

/** The reliability alarms' last pass: the owner and the Team readers (403 for every other reader). */
export function getOpsAlarms(signal?: AbortSignal, ahead = false): Promise<OpsAlarms> {
  const before = writesSent;
  const read = shared(`json ${readKey("/api/ops/status")}`, (s) => getJson<OpsAlarms>("/api/ops/status", s, ahead), signal);
  read.then((got) => {
    if (writesSent === before) writeSessionFresh("/api/ops/status", got);
  }, () => undefined);
  return read;
}

/** Whether a reliability problem is open, from the small read (`?summary=1`: `{configured, open: n}`
 * from the same source as the full list); the full list's `open` array answers the same. Any
 * other shape is an error, never "no problem". Sent as a read-ahead (the nav dot, not content). */
export async function getOpsProblemOpen(signal?: AbortSignal): Promise<boolean> {
  const a = await shared(`json ${readKey("/api/ops/status?summary=1")}`, (s) => getJson<{ configured?: boolean; open?: unknown }>("/api/ops/status?summary=1", s, true), signal);
  const open = a?.open;
  if (typeof open === "number") return !!a.configured && open > 0;
  if (Array.isArray(open)) return !!a.configured && open.length > 0;
  throw new ApiError(502, "ops_summary_shape");
}

export function getHome(signal?: AbortSignal): Promise<HomeResponse> {
  return getSessionFreshRead<HomeResponse>("/api/home", 60_000, signal);
}

/** Home's unified Needs-you list: every source merged and ranked server-side, never cut. */
export function getHomeNeeds(signal?: AbortSignal): Promise<HomeNeeds> {
  return getSessionFreshRead<HomeNeeds>("/api/home/needs", 30_000, signal);
}

export type HomeItemStateValue = "open" | "closed" | "snoozed";

export interface HomeItemStateResult {
  item_id: string;
  state: HomeItemStateValue;
  until?: string | null;
}

/** Close, snooze, or reopen any Home Needs-you item for the signed-in reader. */
export async function setHomeItemState(
  itemId: string,
  state: HomeItemStateValue,
  until?: string,
): Promise<HomeItemStateResult> {
  const json = until ? { item_id: itemId, state, until } : { item_id: itemId, state };
  return (await (await call("/api/home/item-state", { method: "POST", json })).json()) as HomeItemStateResult;
}

/** The sidebar's numbers (late count, the suppliers with the most, recent questions, as-of): small and kept per reader. */
export function getSidebar(signal?: AbortSignal): Promise<SidebarResponse> {
  return getSessionFreshRead<SidebarResponse>("/api/sidebar", 30_000, signal);
}

/** Your briefing: the top events routed to you, every other one counted by type, with the digest preview. */
export function getBriefing(signal?: AbortSignal, view: BriefingView = "all", withPages = false): Promise<Briefing> {
  // withPages: the first page of each group Home lists past its top items comes in the same answer
  const q = [view === "all" ? "" : `view=${view}`, withPages ? "pages=true" : ""].filter(Boolean).join("&");
  return getRead<Briefing>(q ? `/api/briefing?${q}` : "/api/briefing", signal);
}

/** One event type's items of your briefing, a page at a time (a group's "+N more"). */
export function getBriefingItems(
  eventType: string,
  offset = 0,
  view: BriefingView = "all",
  signal?: AbortSignal,
): Promise<BriefingItems> {
  const q = new URLSearchParams({ event_type: eventType, offset: String(offset), limit: "25", view });
  return getFresh<BriefingItems>(`/api/briefing/items?${q}`, 20_000, signal);
}

/** The first page of several event types' items of your briefing in one request (Home's groups). */
export function getBriefingPages(eventTypes: string[], view: BriefingView = "all", signal?: AbortSignal): Promise<BriefingPages> {
  const q = new URLSearchParams({ limit: "25", view });
  for (const t of eventTypes) q.append("event_type", t);
  return getFresh<BriefingPages>(`/api/briefing/pages?${q}`, 20_000, signal);
}

/** The records one check could not judge that you may read (a data note's list), a page at a time. */
export function getBriefingUnjudged(check: string, reason: string, offset = 0, signal?: AbortSignal): Promise<BriefingUnjudged> {
  const q = new URLSearchParams({ check, reason, offset: String(offset), limit: "50" });
  return getFresh<BriefingUnjudged>(`/api/briefing/unjudged?${q}`, 20_000, signal);
}

/** Marks your briefing seen: the next "since your last visit" starts now. */
export async function markBriefingSeen(): Promise<BriefingSeen> {
  return (await (await call("/api/briefing/seen", { method: "POST" })).json()) as BriefingSeen;
}

/** Dismiss or snooze one item the AI watcher flagged in your briefing ("open" undoes it).
 * Only your own briefing changes; nothing is sent. */
export async function setWatcherItemState(
  itemId: string,
  state: WatcherItemStateRequest["state"],
  until?: string,
): Promise<WatcherItemState> {
  const json: WatcherItemStateRequest = until ? { state, until } : { state };
  const path = `/api/briefing/watcher/${encodeURIComponent(itemId)}`;
  return (await (await call(path, { method: "POST", json })).json()) as WatcherItemState;
}

/** Your follows, alert rules and alerts, as your grant shows them now. */
export function getWatchlist(signal?: AbortSignal, ahead = false): Promise<Watchlist> {
  return getFresh<Watchlist>("/api/watch", 30_000, signal, ahead);
}

/** Follow a record you can open (its page's object id), or stop following it. */
export async function setFollowing(objectId: string, on: boolean): Promise<WatchFollow> {
  const res = on
    ? await call("/api/watch/follow", { method: "POST", json: { object_id: objectId } })
    : await call(`/api/watch/follow/${encodeURIComponent(objectId)}`, { method: "DELETE" });
  return (await res.json()) as WatchFollow;
}

/** An alert rule in plain words, compiled and shown back; nothing is kept. */
export async function compileRule(text: string): Promise<WatchRuleDraft> {
  return (await (await call("/api/watch/rules/compile", { method: "POST", json: { text } })).json()) as WatchRuleDraft;
}

/** Keep the very rule you were shown. */
export async function createRule(draft: WatchRuleDraft): Promise<WatchRule> {
  const json = { text: draft.text, spec: draft.spec, digest: draft.digest };
  return (await (await call("/api/watch/rules", { method: "POST", json })).json()) as WatchRule;
}

export async function deleteRule(ruleId: string): Promise<WatchRuleDeleted> {
  return (await (await call(`/api/watch/rules/${encodeURIComponent(ruleId)}`, { method: "DELETE" })).json()) as WatchRuleDeleted;
}

export async function markAlertsRead(alertIds: string[]): Promise<WatchReadResult> {
  return (await (await call("/api/watch/alerts/read", { method: "POST", json: { alert_ids: alertIds } })).json()) as WatchReadResult;
}

/** Every late purchase order you may see, a page at a time, longest late first ("show all"). */
/** Every data-health check: the findings you may see and how many are on records you may not open. */
export function getDataHealth(signal?: AbortSignal): Promise<DataHealth> {
  return getSessionFresh<DataHealth>("/api/data-health", 30_000, signal);
}

/** One check's findings from `offset` (the page after those listed), as this reader may see them. */
export function getDataHealthPage(check: string, offset: number, signal?: AbortSignal, limit = 50): Promise<DataHealth> {
  return getJson<DataHealth>(`/api/data-health?check=${encodeURIComponent(check)}&offset=${Math.max(0, Math.floor(offset))}&limit=${limit}`, signal);
}

/** Every list Records offers (one per business view the reader's door serves). */
export function getRecordViews(signal?: AbortSignal): Promise<RecordViews> {
  return getSessionFresh<RecordViews>("/api/records/views", 120_000, signal);
}

type RecordListRead = { filters?: Record<string, string>; q?: string; sort?: string; direction?: string; offset?: number; facets?: boolean };

/** The exact path of one Records list read. Filter keys are sorted so the same logical
 * filters always make the same path (the read store keys by this string). */
export function recordListPath(view: string, f: RecordListRead): string {
  const q = new URLSearchParams({ view, q: f.q ?? "", offset: String(Math.max(0, Math.floor(f.offset ?? 0))), facets: String(f.facets ?? true) });
  if (f.sort) q.set("sort", f.sort);
  if (f.direction) q.set("direction", f.direction);
  const filters = Object.entries(f.filters ?? {}).filter(([, v]) => v).sort(([a], [b]) => a.localeCompare(b));
  for (const [k, v] of filters) q.append("f", `${k}:${v}`);
  return `/api/records/list?${q.toString()}`;
}

/** One Records list: its filters, text, sort and page. `facets` asks for the filters' choices (the first read of a list). */
export function getRecordList(
  view: string,
  f: RecordListRead,
  signal?: AbortSignal,
): Promise<RecordList> {
  return getSessionFresh<RecordList>(recordListPath(view, f), 20_000, signal);
}

/** Where the findings download as a spreadsheet (all checks, or one). */
export function dataHealthExportHref(check?: string): string {
  return check ? `/api/data-health/export?check=${encodeURIComponent(check)}` : "/api/data-health/export";
}

/** Whether the background jobs behind Home's lists run (reply drafts, autopilot entries, late orders): a stopped job is said, never an empty list. */
export function getFeeds(signal?: AbortSignal): Promise<FeedStates> {
  return getJson<FeedStates>("/api/feeds", signal);
}

export function getLateList(offset = 0, signal?: AbortSignal, limit = 25, stale = false): Promise<LateList> {
  const n = Math.min(100, Math.max(1, Math.floor(limit)));
  return getSessionFreshRead<LateList>(`/api/late?offset=${Math.max(0, Math.floor(offset))}&limit=${n}${stale ? "&stale=true" : ""}`, 30_000, signal);
}

/** Which purchase order: the handle a late list row carries (its first source), or the page's object id. */
export type PoKey = { handle?: string | null; object_id?: string | null };

/** Whether a person closed this order in the Workbench (who, when, why, what came after). */
export function getPoClosure(key: PoKey, signal?: AbortSignal): Promise<PoClosure> {
  const q = key.handle ? `handle=${encodeURIComponent(key.handle)}` : `object_id=${encodeURIComponent(key.object_id ?? "")}`;
  return getFresh<PoClosure>(`/api/purchase-orders/closure?${q}`, 20_000, signal);
}

/** Close the order for everyone, in the Workbench only (nothing is written to the source system). */
export async function closePo(key: PoKey, reason: string | null): Promise<PoClosure> {
  return (await (await call("/api/purchase-orders/close", { method: "POST", json: { ...key, reason } })).json()) as PoClosure;
}

/** Undo a close. */
export async function reopenPo(key: PoKey): Promise<PoClosure> {
  return (await (await call("/api/purchase-orders/reopen", { method: "POST", json: { ...key } })).json()) as PoClosure;
}

/** What needs you and what to do: ranked suggestions, each with how we know, a draft and the actions it offers. */
export function getSuggestions(signal?: AbortSignal, ahead = false): Promise<Suggestions> {
  return getFreshRead<Suggestions>("/api/suggestions", 30_000, signal, ahead);
}

/** One card action as it would be done: the exact payload and request, its checks; nothing is done. */
export async function previewAction(req: ActionRequest, signal?: AbortSignal): Promise<ActionPreview> {
  return (await (await call("/api/actions/preview", { method: "POST", json: req, signal })).json()) as ActionPreview;
}

/** Do the previewed action as yourself, once per idempotency key (a repeat returns the first result). */
export async function confirmAction(req: ActionConfirm): Promise<ActionResult> {
  return (await (await call("/api/actions/confirm", { method: "POST", json: req })).json()) as ActionResult;
}

/** Draft an email for a brief or answer (with its chart attached) for confirm-before-send. */
export async function prepareEmailDraft(req: EmailDraftRequest): Promise<EmailDraftPrepared> {
  return (await (await call("/api/email-draft", { method: "POST", json: req })).json()) as EmailDraftPrepared;
}

/** The write entries you prepared or may approve (approve-to-write). */
export function getWrites(signal?: AbortSignal): Promise<WriteIntentList> {
  return getJson<WriteIntentList>("/api/writes", signal);
}

/** One write entry field by field against the record as read now; nothing is done. */
export function previewWrite(intentId: string, signal?: AbortSignal): Promise<WritePreview> {
  return getJson<WritePreview>(`/api/writes/${encodeURIComponent(intentId)}/preview`, signal);
}

/** Approve the previewed entry as yourself (the second click of a two-step confirm). */
export async function approveWrite(intentId: string, req: WriteApprove): Promise<WriteIntentView> {
  return (await (await call(`/api/writes/${encodeURIComponent(intentId)}/approve`, { method: "POST", json: req })).json()) as WriteIntentView;
}

/** Run an approved entry once: today recorded as "would write" (live writing is off). */
export async function executeWrite(intentId: string, req: WriteExecute): Promise<WriteIntentView> {
  return (await (await call(`/api/writes/${encodeURIComponent(intentId)}/execute`, { method: "POST", json: req })).json()) as WriteIntentView;
}

/** Each of your cards' latest action by you. */
export function getActionStates(signal?: AbortSignal): Promise<ActionStates> {
  // the card states Home, its late list and its suggestion cards all ask for: one read, kept
  // PANE_REUSE_MS (any write drops it), never one request per component
  return getPaneRead<ActionStates>("/api/actions/state", signal);
}

/** One alert's ready-to-use next steps (drafts, links, the change to make in the source system). */
export function getAlertPlaybook(alertId: string, signal?: AbortSignal): Promise<AlertPlaybook> {
  return getFresh<AlertPlaybook>(`/api/alerts/${encodeURIComponent(alertId)}/playbook`, 30_000, signal);
}

/** The record types a meeting prep brief is prepared for (any other fails closed, no request). */
export const BRIEF_TYPES: readonly string[] = ["CalendarEvent", "Meeting", "Customer", "Supplier"];

export function meetingBriefPath(type: string, id: string): string {
  return `/api/brief/${encodeURIComponent(type)}/${encodeURIComponent(id)}`;
}

/** The meeting prep brief of a calendar event, meeting, customer or supplier. */
export function getMeetingBrief(type: string, id: string, signal?: AbortSignal, ahead = false): Promise<Brief> {
  return getFresh<Brief>(meetingBriefPath(type, id), 60_000, signal, ahead);
}

/** Department and week labour hours (hr / ops-management readers only). */
export function getLabour(signal?: AbortSignal, everyWeek = false): Promise<LabourPage> {
  // the last 12 weeks by default (`older` says more are held); every week on request
  return getSessionFresh<LabourPage>(everyWeek ? "/api/labour?weeks=0" : "/api/labour", 30_000, signal);
}

/** The weekly review of the week holding `week` (YYYY-MM-DD; default last week). */
export function getWeeklyReview(week?: string, signal?: AbortSignal, ahead = false): Promise<Brief> {
  return getFresh<Brief>(`/api/brief/weekly${week ? `?week=${encodeURIComponent(week)}` : ""}`, 60_000, signal, ahead);
}

/** The record types a document pack is made for (``operating.document_pack.EXPECTED``). */
export const PACK_TYPES = ["SalesOrder", "CustomerPurchaseOrder", "SalesInvoice", "Shipment", "PurchaseOrder", "SupplierInvoice", "Receipt", "Lot", "Batch"];

/** The documents a party usually asks for about one record, with a drafted reply (never sent here). */
export function getRecordPack(type: string, id: string, signal?: AbortSignal): Promise<RecordPack> {
  return getFresh<RecordPack>(`/api/record-pack/${encodeURIComponent(type)}/${encodeURIComponent(id)}`, 30_000, signal);
}

export function meetingFollowUpPath(meetingId: string): string {
  return `/api/meetings/follow-up/${encodeURIComponent(meetingId)}`;
}

/** A recorded meeting's follow-up (only for its organiser and attendees). */
export function getMeetingFollowUp(meetingId: string, signal?: AbortSignal, ahead = false): Promise<MeetingFollowUpResponse> {
  return getFresh<MeetingFollowUpResponse>(meetingFollowUpPath(meetingId), 30_000, signal, ahead);
}

export function myActionItemsPath(person?: string | null): string {
  const q = person ? `?person=${encodeURIComponent(person)}` : "";
  return `/api/meetings/action-items${q}`;
}

/** My action items from recorded meetings (or one person's, for meetings I organised). */
export function getMyActionItems(person?: string | null, signal?: AbortSignal, ahead = false): Promise<MyActionItemsResponse> {
  return getFresh<MyActionItemsResponse>(myActionItemsPath(person), 30_000, signal, ahead);
}

/** Every pending approval on your alert list, by who it waits on, with a drafted nudge each. */
/** The alert registry: each alert type's measured precision, kind and default. */
export function getAlertKinds(signal?: AbortSignal): Promise<AlertKinds> {
  return getFresh<AlertKinds>("/api/alert-kinds", 60_000, signal);
}

/** Which alert types are yours: what you chose, what was suggested from your work (with why),
 *  and whether each reaches you. Never decided by a department or a job title. */
export async function getAlertAudience(signal?: AbortSignal): Promise<AlertAudience> {
  return (await (await call("/api/alerts/audience", { signal })).json()) as AlertAudience;
}

/** Say one alert type is yours ("mine"), not yours ("not_mine"), or let the suggestion decide (null). */
export async function setAlertAudience(eventType: string, choice: "mine" | "not_mine" | null): Promise<AlertAudience> {
  return (await (await call(`/api/alerts/audience/${encodeURIComponent(eventType)}`, { method: "PUT", json: { choice } })).json()) as AlertAudience;
}

// Your own "needs my reply" list: only your mailbox and one-to-one chats; drafts are sent
// only through a card's preview and your confirm.
export function getReplies(signal?: AbortSignal): Promise<ReplyTriage> {
  return getRead<ReplyTriage>("/api/replies", signal);
}

/** The autopilot area: prepared items you may see, per workflow scores, state and switches. */
export function getAutopilot(signal?: AbortSignal, ahead = false): Promise<AutopilotArea> {
  const key = readKey("/api/autopilot");
  const last = autopilotLast;
  if (last && last.key === key && Date.now() - last.at < AUTOPILOT_REUSE_MS) return Promise.resolve(last.area);
  const before = writesSent;
  const read = getFresh<AutopilotArea>("/api/autopilot", AUTOPILOT_REUSE_MS, signal, ahead);
  // an answer read across a write is not kept
  read.then((area) => void (writesSent === before && (autopilotLast = { key, at: Date.now(), area })), () => undefined);
  return read;
}

// Home asks for the autopilot area twice within a second or two (the needs-me panel, then the
// prepared list once your work is in; each 1-2 s on a busy server): a second ask this soon
// gets the first answer. Any write (and a sign-out) drops it, so a decision is never stale.
const AUTOPILOT_REUSE_MS = 10_000;
let autopilotLast: { key: string; at: number; area: AutopilotArea } | null = null;
let writesSent = 0;
onSessionReset(() => (autopilotLast = null));

/** One thing prepared for you: who wrote, what they wrote, and the reply or the question. */
export type PreparedItem = {
  /** Who wrote the quoted message, and whether it was the reader (the row never shows the reader as the other person). */
  message_from?: string | null; message_mine?: boolean | null;
  item_id: string; sender: string; channel: "mail" | "teams" | "system"; subject: string; message: string;
  kind: "reply" | "your_call" | "job" | "todo" | "alert"; to: string[]; cc: string[]; body: string; edited: boolean;
  /** On an alert: the alert kind whose items it is the same hold as (Home lists both in one section). */
  alert_kind?: string | null;
  /** On an alert: where it is decided or answered (never from the card), and its records. */
  note?: string; links?: { label: string; href: string }[];
  handed_to?: string; handed_from?: string;
  /** On an Assist matter: open or unverified (its source could not be re-checked), when it was last re-checked, and the draft's state (deferred: draft on request; failed: ask again). */
  state?: "open" | "unverified" | null; verified_at?: string | null; plan_status?: string | null; plan_reason?: string | null;
  plan_at?: string | null; requested_at?: string | null;
  /** On an item nobody is named for: the role whose list it is on until one of them takes it. */
  pooled?: string;
  auto_would?: string;
  /** On a job or a to-do: what the event asks to be done, and each system change proposed for it. */
  summary?: string; jobs?: ProposedJob[];
  /** On a reply the model wrote: it can be written again from one line (replyFromLine). */
  redo?: boolean;
  /** Things to do by hand that no prepared change reaches, on any kind of item. */
  todos?: TodoStep[];
  /** The switch it falls under, and whether your replay score earned Auto for it ("always do this"). */
  category?: string; category_label?: string; always_ok?: boolean;
  ask: string; facts: string[]; options?: DecisionOption[]; created_at: string;
  /** Why it was prepared this way, as the preparer recorded it. */
  why?: string | null;
  /** Decisions the plan leaves to you (no reply written yet): choosing one drafts from it. */
  decisions?: { question: string; options: DecisionOption[] }[];
  /** On a draft you edited: what the edit changed, as it is learned for your next drafts. */
  learned?: string[];
  /** Your preferences and memory the draft applied (DraftUse). */
  used_for_draft?: { memory?: { id: number; kind?: string | null; text?: string | null }[]; related?: { id: number; kind?: string | null; text?: string | null }[]; template?: { id: number; name?: string | null; doc_type?: string | null } | null } | null;
  /** Planned next operational act (reply, forward, prepare_document, system_write, ask_person, nothing). */
  next_act?: string | null;
  /** Staged dry-run system changes prepared for this item (confirmed on their own card). */
  prepared_writes?: { prepared_id?: string | null; system?: string | null; operation?: string | null; summary?: string | null; status?: string | null; dry_run?: boolean | null }[];
  /** Proactively prepared research reports, spreadsheets, or draft documents ready to download. */
  prepared_documents?: { file_id?: string | null; name?: string | null; kind?: string | null; download_url?: string | null; summary?: string | null; ask?: string | null; made_on_open?: boolean | null }[];
  /** On an Assist matter: when it is due, and its kind (wait: you are waiting on someone; promise: you said you would). */
  due_at?: string | null; matter_kind?: string | null;
  /** The conversation it belongs to (one row per conversation in a list); a key, never shown. */
  thread?: string | null;
};

/** One choice on a decision: why it fits, the reply it sends (when written) and its risk. */
export type DecisionOption = { label: string; reply: string; why?: string | null; risk?: string | null; recommended?: boolean };

/** Why and evidence for one card on your list, each source opened as you (``card_evidence``). */
export type { CardEvidence } from "./types";

export function cardEvidencePath(itemId: string): string {
  return `/api/autopilot/items/${encodeURIComponent(itemId)}/evidence`;
}

/** The sources a card stands on, most depended on first, each with its line and original link. */
export function getCardEvidence(itemId: string, signal?: AbortSignal): Promise<CardEvidence> {
  return getFresh<CardEvidence>(cardEvidencePath(itemId), 60_000, signal);
}

/** The same evidence for one piece of your own job (each source's who, when, exact line and link). */
export function getPieceEvidence(jobId: string, n: number, signal?: AbortSignal): Promise<CardEvidence> {
  return getFresh<CardEvidence>(
    `/api/assist/jobs/${encodeURIComponent(jobId)}/pieces/${n}/evidence`, 60_000, signal);
}

/** Something to do by hand: which system, which record, what to do (nothing is written). */
export type TodoStep = { system: string; record: string; what: string };

/** One system change an autopilot proposed (nothing prepared or written until you review it). */
export type ProposedJob = {
  index: number; tool: string; system: string; operation: string; reason: string;
  target: Record<string, unknown>; change: Record<string, unknown>;
  prepared_id?: string | null; state?: string | null;
};

/** Review a proposed change: it is prepared as you (read from its system); confirm it on the card. */
export async function prepareAutopilotJob(itemId: string, index: number): Promise<PreparedWrite> {
  return (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/jobs/${index}/prepare`, { method: "POST" })).json()) as PreparedWrite;
}

/** A whole job handed to Assist (``/api/assist/jobs``): its plan, progress and prepared pieces. Nothing is
 * sent or written until a change is confirmed on its own card. */
/** A piece or item re-checked against the records it cites (operating/premise.py):
 * holds, changed (then the piece is ``outdated``) or unchecked (``reason``; never taken for holds). */
export type AssistPremise = {
  status: "holds" | "changed" | "unchecked"; checked_at?: string; reason?: string;
  changed?: { record_id: string; type?: string; label?: string; changed_at?: string | null;
    fields?: { name: string; before?: string | null; after?: string | null; shown?: boolean }[] }[];
};
export type AssistPiece = {
  n: number; title: string; instruction: string; status: "prepared" | "outdated" | "nothing" | "failed" | "screened" | "stopped";
  premise?: AssistPremise | null; prepared_missing?: string[];
  why: string; message: string; summary: string; reply: string;
  ask: { question?: string; options?: { label: string; reply: string }[] } | null;
  proposals: { tool: string; arguments: { system?: string; operation?: string; reason?: string; target?: Record<string, unknown>; change?: Record<string, unknown> } }[];
  todos: { system?: string; record?: string; what?: string }[];
  note: string; warning: string; nothing: string; held_back: { to?: string[]; why?: string }[];
  reads: string[]; tool_reads: { tool?: string; arguments?: unknown; failed?: boolean }[]; reads_traced: boolean;
  records_unread: string[]; unread_reads: { why?: string }[]; planned_records: string[];
  decision: "" | "approved" | "dismissed" | "edited"; edited_text: string; prepared_ids: Record<string, string>;
  changes_over_limit?: number; usd?: string | null;
};
export type AssistJob = {
  job_id: string; text: string; status: "queued" | "running" | "stopping" | "stopped" | "finished" | "failed";
  reason: string; message: string; progress: string; requested_at: string; summary: string;
  checklist: { text: string; piece?: number | null }[]; found: string; not_found: string; nothing: string; planned: number;
  unread: string[]; fallbacks: string[]; plan_reads: string[]; unread_reads: { why?: string }[]; pieces: AssistPiece[]; usd?: number | null;
  /** The card (matter) the job was started from: the list shows the job on that card, not as a second row. */
  from_item?: string | null;
};
export type AssistJobs = { jobs: AssistJob[]; status: "ok" | "not_run"; reason: string };

const ASSIST_CACHE_PATHS = [
  "/api/autopilot/drafts",
  "/api/autopilot/drafts?all_ages=true",
  "/api/assist/jobs",
  "/api/sidebar",
  "/api/suggestions",
  "/api/actions/state",
  "/api/home/needs",
] as const;

/** Immediately drop all cached Assist, Drafts, Suggestions, Home, and Sidebar reads so
 *  navigating away and back never resurrects acted-on items and sidebar counts stay synced. */
export function invalidateAssistCaches(): void {
  const as = viewingAs()?.key ?? "";
  for (const p of ASSIST_CACHE_PATHS) {
    const key = readKey(p);
    freshReads.delete(key);
    etagCache.delete(key);
    paneKept.delete(`pane ${key}`);
    forgetAnswer(p);
    if (typeof window !== "undefined") {
      try {
        window.sessionStorage.removeItem(`${SESSION_CACHE_PREFIX}${as} ${p}`);
        window.sessionStorage.removeItem(`${SESSION_ETAG_PREFIX}${as} ${p}`);
      } catch {
        // private window / quota
      }
      const early = (window as unknown as { __plxEarly?: Record<string, unknown> }).__plxEarly;
      if (early && `r:${p}` in early) {
        delete early[`r:${p}`];
      }
    }
  }
  noteOwnWrite("/api/autopilot/drafts");
  rereadActive();
}

export function getAssistJobs(signal?: AbortSignal, fresh = false): Promise<AssistJobs> {
  if (fresh) return getJson<AssistJobs>("/api/assist/jobs", signal);
  return getSessionFresh<AssistJobs>("/api/assist/jobs", 30_000, signal);
}
/** What a one-click hand-off to Assist asks before it starts the paid job (one sentence everywhere). */
export const ASSIST_JOB_CONFIRM = "Start an Assist job on this? It runs the AI model, which is billed, and prepares work for you to approve. Nothing is sent.";

/** Starts a paid Assist job. Callers send it only on a person's explicit request (a typed job, or a
 * confirm after a one-click hand-off); the server refuses a job without ``confirmed`` (428). */
export async function requestAssistJob(text: string, fromItem?: string | null): Promise<AssistJob> {
  const res = (await (await call("/api/assist/jobs", {
    method: "POST",
    json: { text, confirmed: true, ...(fromItem ? { from_item: fromItem } : {}) },
  })).json()) as AssistJob;
  invalidateAssistCaches();
  return res;
}
export async function stopAssistJob(jobId: string): Promise<AssistJob> {
  const res = (await (await call(`/api/assist/jobs/${encodeURIComponent(jobId)}/stop`, { method: "POST" })).json()) as AssistJob;
  invalidateAssistCaches();
  return res;
}
export type AssistRefineRequest = {
  instruction: string;
  body?: string;
  subject?: string;
  to?: string[];
  cc?: string[];
  kind?: "draft" | "piece" | "item" | "suggestion";
  title?: string;
  context_summary?: string;
  facts?: string[];
  lines?: Record<string, unknown>[];
  fx_rate?: number | null;
  fx_source?: string;
  fx_date?: string;
};

export type AssistRefineChange = {
  field: string;
  summary: string;
};

export type AssistRefineResponse = {
  item_id: string;
  body: string;
  subject: string;
  to: string[];
  cc: string[];
  lines: Record<string, unknown>[];
  fx_rate?: number | null;
  fx_source: string;
  fx_date: string;
  changes: AssistRefineChange[];
  engine: string;
  note: string;
};

/** Refine an Assist draft, reply, or structured Quote/PO payload in-place without leaving Assist.
 *  Never sends messages or writes to external systems; returns a Before/After preview. */
export async function refineAssistItem(itemId: string, body: AssistRefineRequest): Promise<AssistRefineResponse> {
  return (
    await (await call(`/api/assist/items/${encodeURIComponent(itemId)}/refine`, { method: "POST", json: body })).json()
  ) as AssistRefineResponse;
}

export async function decideAssistPiece(
  jobId: string,
  n: number,
  body: { decision: "approved" | "dismissed" | "edited"; text?: string; edits?: Record<string, Record<string, unknown>> },
): Promise<AssistJob> {
  const res = (await (await call(`/api/assist/jobs/${encodeURIComponent(jobId)}/pieces/${n}/decision`, { method: "POST", json: body })).json()) as AssistJob;
  invalidateAssistCaches();
  return res;
}
/** Review one proposed change of a piece: prepared as you (read from its system); confirm it on the card. */
export async function prepareAssistChange(jobId: string, n: number, index: number): Promise<PreparedWrite> {
  const res = (await (await call(`/api/assist/jobs/${encodeURIComponent(jobId)}/pieces/${n}/changes/${index}/prepare`, { method: "POST" })).json()) as PreparedWrite;
  invalidateAssistCaches();
  return res;
}

/** A person's own repeatable Assist workflows (``/api/assist/workflows``): schedule, event or on demand. */
export type AssistWorkflowTriggerKind = "schedule" | "event" | "manual";
export type AssistWorkflowAutonomyMode = "off" | "confirm" | "auto";
export type AssistWorkflowActiveWindow = {
  days?: string[];
  start?: string;
  end?: string;
  start_hour?: number;
  end_hour?: number;
};
export type AssistWorkflowRun = {
  job_id: string; triggered_at: string; kind: "fired" | "run_now"; trigger_note: string; job?: AssistJob | null;
};
export type AssistWorkflow = {
  workflow_id: string; name: string; instruction: string; trigger_kind: AssistWorkflowTriggerKind;
  trigger: Record<string, unknown>; trigger_summary: string; source_kind: "plain_language" | "routine" | "template";
  source_ref: string; status: "active" | "paused" | "stopped"; autonomy_mode?: AssistWorkflowAutonomyMode;
  pause_reason: string; created_at: string; updated_at: string; next_run_at?: string | null;
  last_fired_at?: string | null; consecutive_failures: number; backoff_until?: string | null;
  last_error: string; runs: AssistWorkflowRun[];
};
export type AssistWorkflowTemplate = {
  template_id: string; name: string; description: string; trigger_kind: AssistWorkflowTriggerKind;
  trigger: Record<string, unknown>; trigger_summary: string; instruction: string;
};
export type AssistMinedRoutine = {
  routine_id: string; kind: string; description: string; trigger: Record<string, unknown>;
  mined: Record<string, unknown>; validated: Record<string, unknown>; status: string;
  suggested_name: string; suggested_trigger_kind?: AssistWorkflowTriggerKind;
  suggested_trigger?: Record<string, unknown>; suggested_trigger_summary: string;
};
export type AssistWorkflows = {
  workflows: AssistWorkflow[]; routines: AssistMinedRoutine[]; templates: AssistWorkflowTemplate[];
  status: "ok" | "not_run"; reason: string;
  /** Whether scheduled and event workflows fire by themselves on this server (the trigger timer's own state). */
  triggers?: "on" | "off" | "unknown"; triggers_reason?: string;
};
export type AssistWorkflowParsed = {
  name: string; instruction: string; trigger_kind: AssistWorkflowTriggerKind;
  trigger: Record<string, unknown>; trigger_summary: string;
  autonomy_mode?: AssistWorkflowAutonomyMode;
};
export type AssistWorkflowCreate = {
  plain_text?: string; template_id?: string; routine_id?: string; name?: string; instruction?: string;
  trigger_kind?: AssistWorkflowTriggerKind; trigger?: Record<string, unknown>;
  autonomy_mode?: AssistWorkflowAutonomyMode;
};
export type AssistWorkflowDryRunRequest = {
  name?: string; instruction: string; trigger_kind: AssistWorkflowTriggerKind;
  trigger: Record<string, unknown>; autonomy_mode?: AssistWorkflowAutonomyMode;
};
export type AssistWorkflowDryRunResult = {
  ok: boolean; trigger_kind: AssistWorkflowTriggerKind; trigger: Record<string, unknown>;
  trigger_summary: string; autonomy_mode: AssistWorkflowAutonomyMode;
  next_run_at?: string | null; in_active_window: boolean; matched_count: number;
  matches: { note: string; detail: string }[]; summary: string;
};
export type AssistWorkflowRunResult = { workflow: AssistWorkflow; job: AssistJob };

export function getAssistWorkflows(signal?: AbortSignal): Promise<AssistWorkflows> {
  return getSessionFresh<AssistWorkflows>("/api/assist/workflows", 30_000, signal);
}
export async function parseAssistWorkflow(text: string): Promise<AssistWorkflowParsed> {
  return (await (await call("/api/assist/workflows/parse", { method: "POST", json: { text } })).json()) as AssistWorkflowParsed;
}
export async function createAssistWorkflow(body: AssistWorkflowCreate): Promise<AssistWorkflow> {
  return (await (await call("/api/assist/workflows", { method: "POST", json: body })).json()) as AssistWorkflow;
}
export async function updateAssistWorkflow(
  id: string,
  body: {
    name?: string;
    instruction?: string;
    trigger_kind?: AssistWorkflowTriggerKind;
    trigger?: Record<string, unknown>;
    autonomy_mode?: AssistWorkflowAutonomyMode;
  },
): Promise<AssistWorkflow> {
  return (await (await call(`/api/assist/workflows/${encodeURIComponent(id)}`, { method: "PATCH", json: body })).json()) as AssistWorkflow;
}
export async function dryRunAssistWorkflow(
  idOrDraft: string | AssistWorkflowDryRunRequest,
): Promise<AssistWorkflowDryRunResult> {
  if (typeof idOrDraft === "string") {
    return (await (await call(`/api/assist/workflows/${encodeURIComponent(idOrDraft)}/dry-run`, { method: "POST" })).json()) as AssistWorkflowDryRunResult;
  }
  return (await (await call("/api/assist/workflows/dry-run", { method: "POST", json: idOrDraft })).json()) as AssistWorkflowDryRunResult;
}
export async function pauseAssistWorkflow(id: string): Promise<AssistWorkflow> {
  return (await (await call(`/api/assist/workflows/${encodeURIComponent(id)}/pause`, { method: "POST" })).json()) as AssistWorkflow;
}
export async function resumeAssistWorkflow(id: string): Promise<AssistWorkflow> {
  return (await (await call(`/api/assist/workflows/${encodeURIComponent(id)}/resume`, { method: "POST" })).json()) as AssistWorkflow;
}
export async function stopAssistWorkflow(id: string): Promise<AssistWorkflow> {
  return (await (await call(`/api/assist/workflows/${encodeURIComponent(id)}/stop`, { method: "POST" })).json()) as AssistWorkflow;
}
export async function deleteAssistWorkflow(id: string): Promise<AssistWorkflow> {
  return (await (await call(`/api/assist/workflows/${encodeURIComponent(id)}`, { method: "DELETE" })).json()) as AssistWorkflow;
}
export async function runAssistWorkflow(id: string): Promise<AssistWorkflowRunResult> {
  return (await (await call(`/api/assist/workflows/${encodeURIComponent(id)}/run`, { method: "POST" })).json()) as AssistWorkflowRunResult;
}

/** Your own Teams sign-in, so a Teams reply you confirm posts as you (never the token). */
export type TeamsConnection = { connected: boolean; scopes?: string[]; connected_at?: string | null; used_at?: string | null; missing?: string[] };

export function getTeamsConnection(signal?: AbortSignal): Promise<TeamsConnection> {
  return getPaneRead<TeamsConnection>("/api/teams/connection", signal);   // shared with the page's early read; a write drops it
}

/** Start your one-time Teams sign-in: the Microsoft address to open. */
export async function startTeamsConnect(): Promise<{ url: string }> {
  return (await (await call("/api/teams/connect", { method: "POST" })).json()) as { url: string };
}

export async function forgetTeams(): Promise<TeamsConnection> {
  return (await (await call("/api/teams/connection", { method: "DELETE" })).json()) as TeamsConnection;
}

/** The list: what is shown, how many more are older than its 14 days, and whether it is off or stale (said, never hidden). */
export type DraftList = { items: PreparedItem[]; never_senders?: string[]; older?: number; status?: string | null; reason?: string; stale_since?: string | null };

/** Your open work, newest first (the one list Home reads too); the last 14 days unless ``allAges``. */
export async function getAutopilotDrafts(signal?: AbortSignal, allAges = false, ahead = false): Promise<DraftList> {
  return getFresh<DraftList>(allAges ? "/api/autopilot/drafts?all_ages=true" : "/api/autopilot/drafts", 30_000, signal, ahead);
}

/** Ask for this item's draft now; it is prepared and the list shows it when ready. */
export async function requestDraft(itemId: string): Promise<{ status: "working" }> {
  return (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/draft`, { method: "POST" })).json()) as { status: "working" };
}

/** Never (or again) prepare anything for you from one sender; your list comes back. */
export async function setNeverSender(sender: string, never: boolean): Promise<{ items: PreparedItem[]; never_senders?: string[] }> {
  return (await (await call("/api/autopilot/never", { method: "POST", json: { sender, never } })).json()) as { items: PreparedItem[]; never_senders?: string[] };
}

/** Whom an alert on your list can be passed to: a key and a name each. */
export function getAutopilotColleagues(signal?: AbortSignal): Promise<ViewAsPeople> {
  return getFresh<ViewAsPeople>("/api/autopilot/colleagues", 60_000, signal);
}

/** Pass an Assist item or alert on your list to a colleague (with an optional note), under their own access. */
export async function handAutopilotItem(itemId: string, to: string, note?: string): Promise<{ items: PreparedItem[] }> {
  const trimmed = note?.trim();
  const payload = trimmed ? { to, note: trimmed } : { to };
  return (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/hand`, { method: "POST", json: payload })).json()) as { items: PreparedItem[] };
}

/** Take an item your role holds (nobody named for it): yours alone from now. */
export async function takeAutopilotItem(itemId: string): Promise<{ items: PreparedItem[] }> {
  return (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/take`, { method: "POST" })).json()) as { items: PreparedItem[] };
}

/** Always do this: Auto for this item's sender, or its whole switch (only where it was earned). */
export async function alwaysDoThis(itemId: string, scope: "sender" | "category"): Promise<AutopilotArea> {
  return (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/always`, { method: "POST", json: { scope } })).json()) as AutopilotArea;
}

/** Your own limits on one switch's Auto: senders, days, hours (US Eastern), a stricter bar. */
export type SwitchLimits = { senders: string[]; days: number[]; start?: string | null; end?: string | null; min_percent?: number | null };
export async function setSwitchLimits(choice: string, limits: SwitchLimits): Promise<AutopilotArea> {
  return (await (await call("/api/autopilot/conditions", { method: "POST", json: { choice, ...limits } })).json()) as AutopilotArea;
}

/** The reply to a "your call" card, written from your one line and kept as your edit. */
export async function replyFromLine(itemId: string, line: string): Promise<AutopilotItem> {
  return (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/reply-from-line`, { method: "POST", json: { line } })).json()) as AutopilotItem;
}

/** Accept, edit, reject or snooze an item of yours (accept: a recorded dry run unless live). */
export async function decideAutopilotItem(itemId: string, body: AutopilotDecisionRequest): Promise<AutopilotItem> {
  const res = (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/decision`, { method: "POST", json: body })).json()) as AutopilotItem;
  invalidateAssistCaches();
  return res;
}

/** Reopen a previously done, dismissed, or snoozed Assist/Autopilot item so it returns to the active queue. */
export async function reopenAutopilotItem(itemId: string, _reason = "undo"): Promise<{ ok: boolean }> {
  await setHomeItemState(itemId.startsWith("matter:") ? itemId : `matter:${itemId}`, "open");
  invalidateAssistCaches();
  return { ok: true };
}

/** An order or PO you prepared, held until its checks are settled. */
export function getEntryHold(entryId: string, signal?: AbortSignal): Promise<EntryHold> {
  return getJson<EntryHold>(`/api/entries/${encodeURIComponent(entryId)}`, signal);
}

/** Enter or confirm one value of your held entry. Nothing is written to BC: with no check
 * left the entry goes to the write desk for a colleague to approve. */
export async function confirmEntryValue(entryId: string, body: EntryConfirm): Promise<EntryHold> {
  return (await (await call(`/api/entries/${encodeURIComponent(entryId)}/confirm`, { method: "POST", json: body })).json()) as EntryHold;
}

/** A change Ask or your autopilot prepared: before and after, and what confirming does now. */
export function getPrepared(preparedId: string, signal?: AbortSignal): Promise<PreparedWrite> {
  return getJson<PreparedWrite>(`/api/prepared/${encodeURIComponent(preparedId)}`, signal);
}

/** Your second, Confirm click on a prepared change you previewed; dismiss and undo too. */
export async function preparedStep(
  preparedId: string,
  step: "confirm" | "dismiss" | "undo" | "retry",
  previewHash?: string,
): Promise<PreparedWrite> {
  const path = `/api/prepared/${encodeURIComponent(preparedId)}/${step}`;
  const init = step === "confirm" ? { method: "POST", json: { confirm: true, preview_hash: previewHash } } : { method: "POST" };
  const res = (await (await call(path, init)).json()) as PreparedWrite;
  invalidateAssistCaches();
  return res;
}

/** A drafted document's upload to SharePoint: before and after, re-checked as you now. */
export function getUpload(uploadId: string, signal?: AbortSignal): Promise<UploadPreview> {
  return getJson<UploadPreview>(`/api/instruct/uploads/${encodeURIComponent(uploadId)}`, signal);
}

/** Approve the upload you previewed (your second, Confirm click). */
export async function approveUpload(uploadId: string, previewHash: string): Promise<UploadPreview> {
  return (await (await call(`/api/instruct/uploads/${encodeURIComponent(uploadId)}/approve`, {
    method: "POST",
    json: { confirm: true, preview_hash: previewHash },
  })).json()) as UploadPreview;
}

/** Fill a form for a record: a new file and every blank with its source, to review. */
export async function fillForm(body: DocFillRequest): Promise<InstructFill> {
  return (await (await call("/api/doc-fill", { method: "POST", json: body })).json()) as InstructFill;
}

/** Switch one of your own autopilot workflows on or off (only your own; on only once it
 * passed its check for you). Answers the area as it now reads. */
export async function setAutopilotOptIn(workflow: string, on: boolean): Promise<AutopilotArea> {
  return (await (await call("/api/autopilot/opt-in", { method: "POST", json: { workflow, on } })).json()) as AutopilotArea;
}

/** Set one category of your own work to off, confirm (prepared in full; one click of yours
 * performs it) or auto (performed by itself only where your replay score earned it; 409
 * otherwise). Answers the area as it now reads. */
export async function setMyWorkMode(choice: string, mode: "off" | "confirm" | "auto"): Promise<AutopilotArea> {
  return (await (await call("/api/autopilot/mode", { method: "POST", json: { choice, mode } })).json()) as AutopilotArea;
}

/** Owner only: acknowledge that a workflow passed its check for a role (the owner is told
 * once; it turns nothing on). Answers the area as it now reads. */
export async function ackAutopilotNotice(role: string, workflow: string): Promise<AutopilotArea> {
  return (await (await call("/api/autopilot/notices/ack", { method: "POST", json: { role, workflow } })).json()) as AutopilotArea;
}

/** Pause (or resume) everything you switched on, at once. */
export async function setAutopilotPaused(paused: boolean): Promise<AutopilotArea> {
  return (await (await call("/api/autopilot/pause", { method: "POST", json: { paused } })).json()) as AutopilotArea;
}

/** Owner only: the write path's global kill switch. */
export async function setAutopilotGlobal(globalOff: boolean): Promise<AutopilotSwitches> {
  return (await (await call("/api/autopilot/switches", { method: "POST", json: { global_off: globalOff } })).json()) as AutopilotSwitches;
}

/** One workflow: trigger, conditions, actions, gate, mode, caught and missed, history. */
export function getAutopilotWorkflow(workflow: string, signal?: AbortSignal): Promise<AutopilotWorkflowDetail> {
  return getFresh<AutopilotWorkflowDetail>(`/api/autopilot/workflows/${encodeURIComponent(workflow)}`, 20_000, signal);
}

/** Owner only: a workflow's mode (off, suggest, draft, auto with approval, watch). */
export async function setAutopilotMode(workflow: string, mode: AutopilotMode, role?: string | null): Promise<AutopilotWorkflowDetail> {
  return (await (await call(`/api/autopilot/workflows/${encodeURIComponent(workflow)}/mode`, { method: "PUT", json: { mode, role: role ?? null } })).json()) as AutopilotWorkflowDetail;
}

/** The triggers, conditions and actions the builder offers. */
export function getAutopilotCatalog(signal?: AbortSignal): Promise<AutopilotCatalog> {
  return getFresh<AutopilotCatalog>("/api/autopilot/catalog", 120_000, signal);
}

/** Owner only: keep a drafted workflow (it starts in Draft mode, never live). */
export async function draftAutopilotWorkflow(body: AutopilotWorkflowDraft): Promise<AutopilotDraftKept> {
  return (await (await call("/api/autopilot/workflows", { method: "POST", json: body })).json()) as AutopilotDraftKept;
}

/** Owner only: try a workflow on past days. Nothing is sent or written. */
export async function replayAutopilotWorkflow(workflow: string, days: number): Promise<AutopilotReplay> {
  return (await (await call(`/api/autopilot/workflows/${encodeURIComponent(workflow)}/replay`, { method: "POST", json: { days } })).json()) as AutopilotReplay;
}

/** The workflows that run on a schedule. */
export function getAutopilotSchedules(signal?: AbortSignal): Promise<AutopilotSchedules> {
  return getFresh<AutopilotSchedules>("/api/autopilot/schedules", 30_000, signal);
}

/** Owner only: the write path's audit log, newest first. */
export function getAutopilotAudit(signal?: AbortSignal, ahead = false): Promise<AutopilotAudit> {
  return getFresh<AutopilotAudit>("/api/autopilot/audit", 20_000, signal, ahead);
}

/** Owner only: undo a live action once through its recorded inverse. */
export async function undoAutopilotAction(key: string): Promise<AutopilotAudit> {
  return (await (await call(`/api/autopilot/audit/${encodeURIComponent(key)}/undo`, { method: "POST" })).json()) as AutopilotAudit;
}

// The Team view: everyone for the owner and the named Team readers, else only your own row.
export function getTeam(signal?: AbortSignal): Promise<TeamView> {
  return getSessionFresh<TeamView>("/api/team", 30_000, signal);
}

/** Monthly and YTD dual-currency revenue audit (USD | CAD | Functional CAD). */
export function getCurrencyAudit(
  opts?: { year?: number; since?: string; until?: string; customerHandle?: string },
  signal?: AbortSignal,
): Promise<CurrencyAuditResponse> {
  const qs = new URLSearchParams();
  if (opts?.year !== undefined) qs.set("year", String(opts.year));
  if (opts?.since) qs.set("since", opts.since);
  if (opts?.until) qs.set("until", opts.until);
  if (opts?.customerHandle) qs.set("customer_handle", opts.customerHandle);
  const suffix = qs.toString();
  const path = suffix ? `/api/finance/currency-audit?${suffix}` : "/api/finance/currency-audit";
  return getFresh<CurrencyAuditResponse>(path, 30_000, signal);
}

/** Live Assist learning & anticipation health (caller's own by default; company for full-access). */
export function getLearningHealth(
  scope: "me" | "company" = "me",
  signal?: AbortSignal,
): Promise<LearningHealthResponse> {
  const path =
    scope === "company"
      ? "/api/assist/learning-health?scope=company"
      : "/api/assist/learning-health";
  return getFresh<LearningHealthResponse>(path, 30_000, signal);
}

/** Open threads awaiting reply, tasks and alerts per team; per person your own and the teams the owner granted you. */
export function getWorkload(signal?: AbortSignal): Promise<Workload> {
  return getSessionFresh<Workload>("/api/workload", 30_000, signal);
}

/** The owner's grant sheet: each person's team and the teams they see per person (403 for everyone else). */
export function getWorkloadGrants(signal?: AbortSignal): Promise<WorkloadGrantSheet> {
  return getSessionFresh<WorkloadGrantSheet>("/api/workload/grants", 30_000, signal);
}

/** The owner saves the whole assignment (entries for people the sheet never shows are kept by the server). */
export async function setWorkloadGrants(body: WorkloadGrants): Promise<WorkloadGrants> {
  return (await (await call("/api/workload/grants", { method: "POST", json: body })).json()) as WorkloadGrants;
}

export function teamPersonPath(key: string): string {
  return `/api/team/${encodeURIComponent(key)}`;
}

// One person's drill-down (404 for a person you may not open).
export function getTeamPerson(key: string, signal?: AbortSignal, ahead = false): Promise<TeamPersonDetail> {
  return getFresh<TeamPersonDetail>(teamPersonPath(key), 30_000, signal, ahead);
}


// An item's label and artwork changes from your own alert list.
export function getLabelChanges(objectId: string, signal?: AbortSignal): Promise<LabelChanges> {
  return getFresh<LabelChanges>(`/api/label-changes/${encodeURIComponent(objectId)}`, 30_000, signal);
}

export function getLabelRevisions(objectId: string, signal?: AbortSignal): Promise<LabelRevisions> {
  return getFresh<LabelRevisions>(`/api/label-revisions/${encodeURIComponent(objectId)}`, 30_000, signal);
}

export function getApprovals(signal?: AbortSignal): Promise<ApprovalsQueue> {
  return getSessionFreshRead<ApprovalsQueue>("/api/approvals", 30_000, signal);
}

/** Calendar events in the next 14 days, each with its brief link. */
export function getUpcomingMeetings(signal?: AbortSignal): Promise<UpcomingMeetings> {
  return getSessionFreshRead<UpcomingMeetings>("/api/brief/meetings", 60_000, signal);
}

/** Your confirmed actions, newest first. */
export function getActionsLog(signal?: AbortSignal, ahead = false): Promise<ActionsLog> {
  return getFresh<ActionsLog>("/api/actions/log", 20_000, signal, ahead);
}

export function suggest(q: string, signal?: AbortSignal, limit = 8): Promise<SuggestResponse> {
  const n = Math.max(1, Math.min(20, Math.floor(limit)));
  const path = `/api/suggest?q=${encodeURIComponent(searchTermOf(q).slice(0, 100))}&limit=${n}`;
  const hit = peekFresh<SuggestResponse>(path);
  if (hit !== undefined) return Promise.resolve(hit);
  if (signal) {
    return getJson<SuggestResponse>(path, signal).then((v) => {
      seedFresh(path, v, 30_000);
      return v;
    });
  }
  return getFresh<SuggestResponse>(path, 30_000);
}

export function bizPagePath(kind: BizKind, key: { h?: string; chain?: string; record?: string }): string {
  const q = new URLSearchParams({ kind });
  // identifiers whole: a cut handle is another handle (the server refuses one past its bound)
  if (key.h) q.set("h", key.h);
  if (key.chain) q.set("chain", key.chain);
  // a record id: the page of the row it was read into (404 when the door has none)
  if (key.record && !key.h) q.set("record", key.record);
  return `/api/biz/page?${q.toString()}`;
}

/** A business record page (customer, chain, supplier account; PO or customer order). */
export function bizPage(kind: BizKind, key: { h?: string; chain?: string; record?: string }, signal?: AbortSignal, reuse = true, ahead = false): Promise<BizPage> {
  const path = bizPagePath(kind, key);
  return reuse ? getPaneRead<BizPage>(path, signal, ahead) : getJson<BizPage>(path, signal, ahead);
}

/** Projection type names (PurchaseOrder, SalesOrder, ...). Anything else fails closed. */
const OBJECT_TYPE = /^[A-Za-z][A-Za-z0-9_]{0,59}$/;

export function isObjectType(t: string): boolean {
  return OBJECT_TYPE.test(t);
}

// A record page read when its link is hovered (`prefetchRecord`), taken once by the page's own
// read if it asks within AHEAD_RECORD_MS, so a click lands on a read already under way or done.
// Kept for the person who hovered only (key: view-as), dropped on any write and a sign-out; the
// server decides what each read returns as it does for any other read.
const AHEAD_RECORD_MS = 15_000;
const AHEAD_RECORD_MAX = 4;
const recordAhead = new Map<string, { at: number; read: Promise<unknown>; ctl: AbortController }>();
export function cancelPrefetchRecords(): void {
  const pending = [...recordAhead.values()];
  recordAhead.clear();
  for (const e of pending) e.ctl.abort();
}
onSessionReset(cancelPrefetchRecords);
function takeAhead<T>(path: string, signal?: AbortSignal): Promise<T> | null {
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

/** A record's page; `quick`: a first read without the checks (`complete` false) to show
 * while the full page is read. */
export function getObject(type: string, id: string, signal?: AbortSignal, quick = false, bypassCache = false): Promise<ObjectPage> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  const path = `/api/object/${type}/${encodeURIComponent(id)}${quick ? "?quick=1" : ""}`;
  const ahead = quick && !bypassCache && !signal?.aborted ? takeAhead<ObjectPage>(path, signal) : null;
  if (!ahead) return getRead<ObjectPage>(path, signal);
  return ahead.then((page) => (page?.reading ? getRead<ObjectPage>(path, signal) : page));
}

/** A record's core read: its own details only (`core`, status "reading"), served before the
 * quick read while its status, timeline, links and documents are read. */
export function getObjectCore(type: string, id: string, signal?: AbortSignal): Promise<ObjectPage> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  const path = `/api/object/${type}/${encodeURIComponent(id)}?quick=1&core=1`;
  return (!signal?.aborted ? takeAhead<ObjectPage>(path, signal) : null) ?? shared(readKey(path), (s) => getJson<ObjectPage>(path, s), signal);
}

export function exploreReadPath(type: string, id: string): string {
  return `/api/explore/${type}/${encodeURIComponent(id)}`;
}

/** A record's neighbours one hop out, by kind of link, as this reader may see them (the
 * link explorer). Walking on is this call for a neighbour. */
export function getExplore(type: string, id: string, signal?: AbortSignal, ahead = false): Promise<Explore> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<Explore>(exploreReadPath(type, id), 30_000, signal, ahead);
}

export function historyReadPath(type: string, id: string, cursor?: string | null): string {
  const qs = cursor ? `?cursor=${encodeURIComponent(cursor)}` : "";
  if (type === "PurchaseOrder") return `/api/page/history/${encodeURIComponent(id)}${qs}`;
  return `/api/history/${type}/${encodeURIComponent(id)}${qs}`;
}

/** A record's change log, newest first, a page at a time (`cursor`: the page before's
 * `next_cursor`), as this reader may read it. */
export function getHistory(type: string, id: string, cursor?: string | null, signal?: AbortSignal, ahead = false): Promise<RecordHistory> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<RecordHistory>(historyReadPath(type, id, cursor), 30_000, signal, ahead);
}

/** The record as recorded at a date (its end) or an ISO time with zone. */
export function getAsOf(type: string, id: string, at: string, signal?: AbortSignal): Promise<RecordAsOf> {
  if (!isObjectType(type) || !id || id.length > 700 || !/^\d{4}-\d{2}-\d{2}/.test(at)) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<RecordAsOf>(`/api/as-of/${type}/${encodeURIComponent(id)}?at=${encodeURIComponent(at)}`, 60_000, signal);
}

/** The slow sections of a record's page, read after its quick first read and merged in
 * (`mergeSection`): the late check, people, landed cost, how we know, the margin, what a
 * person works on, the lists from customers' and suppliers' sheets and mail and a product's formula. */
export const PAGE_SECTIONS: readonly SectionName[] = ["late", "people", "landed_cost", "trail", "margin", "knows", "documents", "formula"];
/** The record types whose page has the documents section (`operator_api.record_documents.LISTS`). */
export const DOCUMENT_LIST_TYPES: readonly string[] = ["Customer", "Supplier", "Product", "FgItem"];

export function getObjectSection(section: SectionName, type: string, id: string, signal?: AbortSignal, reuse = false): Promise<ObjectSection> {
  if (!PAGE_SECTIONS.includes(section) || !isObjectType(type) || !id || id.length > 700)
    return Promise.reject(new ApiError(404, "not_found"));
  const path = `/api/object-section/${section}/${type}/${encodeURIComponent(id)}`;
  // reuse: a pane's read (Home's detail), kept a few seconds (``getPaneRead``)
  return reuse ? getPaneRead<ObjectSection>(path, signal) : getJson<ObjectSection>(path, signal);
}

export function impactWhyPath(type: string, id: string): string {
  return `/api/object-impact/why/${type}/${encodeURIComponent(id)}`;
}

/** An order's Why panel, read on demand: its links followed back to what held it up. */
export function getImpactWhy(type: string, id: string, signal?: AbortSignal, ahead = false): Promise<ImpactPanel> {
  if (!isObjectType(type) || !id || id.length > 700) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<ImpactPanel>(impactWhyPath(type, id), 30_000, signal, ahead);
}

/** `page` with one section merged, as the full page (no `quick`) carries it. */
export function mergeSection(page: ObjectPage, s: ObjectSection): ObjectPage {
  if (s.object_id !== page.object_id) return page;
  switch (s.section) {
    case "late":
      return { ...page, ...(s.status ? { status: s.status } : {}), late_lines: s.late_lines ?? [] };
    case "people":
      return { ...page, people: s.people ?? null };
    case "landed_cost":
      return { ...page, landed_cost: s.landed_cost ?? null };
    case "trail":
      return { ...page, trail: s.trail ?? null, ...(s.not_found ? { not_found: s.not_found } : {}), ...(s.proposals ? { proposals: s.proposals } : {}) };
    case "margin":
      return { ...page, profitability: s.profitability ?? null, profitability_choices: s.profitability_choices ?? [] };
    case "knows":
      return { ...page, knows: s.knows ?? null };
    case "documents":
      return { ...page, documents: s.documents ?? null };
    case "formula":
      return { ...page, formula: s.formula ?? null };
  }
  return page;
}

/** `lines`: a calculation's records one per line (default: one per document, with its line count). */
export function sourceReadPath(handle: string, textOffset = 0, lines = false): string {
  const off = Number.isSafeInteger(textOffset) && textOffset > 0 ? `&text_offset=${textOffset}` : "";
  return `/api/source?handle=${encodeURIComponent(handle)}${off}${lines ? "&lines=true" : ""}`;
}

export function getSource(handle: string, textOffset = 0, signal?: AbortSignal, ahead = false, lines = false): Promise<SourceView> {
  if (!handle || handle.length < 3 || handle.length > 2000) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<SourceView>(sourceReadPath(handle, textOffset, lines), 60_000, signal, ahead);
}

/** Files you may open (mail attachments and SharePoint files) whose name or folder holds every word of `q`, newest copy first. */
export function searchFiles(q: string, cursor = "", limit = 25, signal?: AbortSignal): Promise<FileList> {
  const qs = new URLSearchParams({ q: q.slice(0, 200), limit: String(limit) });
  if (cursor) qs.set("cursor", cursor);
  return getFresh<FileList>(`/api/files?${qs.toString()}`, 30_000, signal);
}

/** Files you may open that are linked to one record (its handle). */
export function recordFiles(record: string, cursor = "", limit = 25, signal?: AbortSignal): Promise<FileList> {
  const qs = new URLSearchParams({ record, limit: String(limit) });
  if (cursor) qs.set("cursor", cursor);
  return getFresh<FileList>(`/api/files?${qs.toString()}`, 30_000, signal);
}

/** The files one record went out or came in as (mail attachments whose text holds its number), as you may open them, first the ones that also name its customer or PO. */
export function documentFiles(record: string, cursor = "", limit = 25, signal?: AbortSignal): Promise<FileList> {
  const qs = new URLSearchParams({ carrying: record, limit: String(limit) });
  if (cursor) qs.set("cursor", cursor);
  return getFresh<FileList>(`/api/files?${qs.toString()}`, 30_000, signal);
}

/** The original file behind a mail attachment or SharePoint handle, as you may open it (404: not yours to open; 410: only its text was kept). */
export async function fileOriginal(handle: string, signal?: AbortSignal): Promise<Blob> {
  const res = await call(`/api/files/original?handle=${encodeURIComponent(handle)}`, { signal });
  return res.blob();
}

/** The records citing a source, as this reader may read them (404 when the source isn't theirs to open). */
export function getSourceRecords(handle: string, signal?: AbortSignal): Promise<SourceRecords> {
  if (!handle || handle.length < 3 || handle.length > 2000) return Promise.reject(new ApiError(404, "not_found"));
  return getFresh<SourceRecords>(`/api/source/records?handle=${encodeURIComponent(handle)}`, 30_000, signal);
}

/** The app's version, attached to every piece of feedback (never anything else about the browser). */
export const APP_VERSION = process.env.NEXT_PUBLIC_APP_VERSION || "0.1.0";

/** Where the reader is: the app path and query, never the host (works the same on every OS). */
function currentPage(): string | undefined {
  if (typeof window === "undefined") return undefined;
  return (window.location.pathname + window.location.search).slice(0, 300);
}

export async function sendFeedback(body: FeedbackRequest): Promise<FeedbackResponse> {
  const json: FeedbackRequest = { page: currentPage(), app_version: APP_VERSION, ...body };
  return (await (await call("/api/feedback", { method: "POST", json })).json()) as FeedbackResponse;
}

/** Say whether a data notebook note holds (agreeing confirms it; not holding disputes it). */
export async function checkNote(noteId: string, body: NotebookCheckRequest): Promise<NotebookNote> {
  return (await (await call(`/api/notebook/${encodeURIComponent(noteId)}/check`, { method: "POST", json: body })).json()) as NotebookNote;
}

/** A note the Workbench keeps about a person's work (the people map), as the reader may read it. */
export interface PersonNote {
  id: string;
  text: string;
  status: "candidate" | "confirmed" | "unconfirmed" | "disputed";
  source: string;
  at: string;
  by: string;
  confirmed_by?: string | null;
  evidence: Record<string, unknown>[];
  can_check: boolean;
  supported_at?: string | null;
  faded?: boolean;
  outranked?: boolean;
}

export interface PersonNotes {
  about: string;
  name?: string | null;
  read_through?: string | null;
  notes: PersonNote[];
  hidden: number;
  questions: { id: string; question: string; why?: string | null }[];
}

/** What the Workbench noted about a person's work (``me``: the reader), as they may read it. */
export async function getPersonNotes(about = "me", signal?: AbortSignal): Promise<PersonNotes> {
  return (await (await call(`/api/people/notes?about=${encodeURIComponent(about)}`, { signal })).json()) as PersonNotes;
}

/** Correct what was noted about your own work in your words; it outranks the notes it replaces. */
export async function correctMyNotes(text: string, replaces: string[] = []): Promise<PersonNote> {
  return (await (await call("/api/people/notes/correct", { method: "POST", json: { text, replaces } })).json()) as PersonNote;
}

/** A briefing or alert item: useful, not useful or wrong. */
export async function sendItemFeedback(body: ItemFeedbackRequest): Promise<FeedbackResponse> {
  const json: ItemFeedbackRequest = { page: currentPage(), app_version: APP_VERSION, ...body };
  return (await (await call("/api/feedback/item", { method: "POST", json })).json()) as FeedbackResponse;
}

/** A note on a page, a record, a list, the app or anything else. */
export async function sendNoteFeedback(body: NoteFeedbackRequest): Promise<FeedbackResponse> {
  const json: NoteFeedbackRequest = { page: currentPage(), app_version: APP_VERSION, ...body };
  return (await (await call("/api/feedback/note", { method: "POST", json })).json()) as FeedbackResponse;
}

export async function getFeedback(
  filters: { kind?: string; page?: string; status?: string; order?: "newest" | "oldest"; offset?: number; limit?: number } = {},
  signal?: AbortSignal,
): Promise<FeedbackList> {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(filters)) if (v !== undefined && v !== "") q.set(k, String(v));
  const tail = q.toString();
  return getSessionFresh<FeedbackList>(`/api/feedback${tail ? `?${tail}` : ""}`, 30_000, signal);
}

/** What Ask and Genie asked for that nothing defines, most asked first (the owner and the admins only). */
export function getGaps(signal?: AbortSignal): Promise<GapList> {
  return getSessionFresh<GapList>("/api/answers/gaps", 30_000, signal);
}

/** Candidate shared measure definitions captured from usage or proposed for review. */
export function getMeasureCandidates(status?: MeasureCandidateStatus, signal?: AbortSignal): Promise<MeasureCandidateList> {
  const tail = status ? `?status=${encodeURIComponent(status)}` : "";
  return getSessionFresh<MeasureCandidateList>(`/api/measures/candidates${tail}`, 30_000, signal);
}

/** Propose a saved chart, accepted answer, or SQL statement as a shared measure definition. */
export async function proposeMeasureCandidate(body: MeasureCandidatePropose): Promise<MeasureCandidate> {
  const res = await call("/api/measures/candidates", { method: "POST", json: body });
  return (await res.json()) as MeasureCandidate;
}

/** Owner-only: approve a candidate and promote it into live shared measure definitions. */
export async function approveMeasureCandidate(id: string, body?: MeasureCandidateApprove): Promise<MeasureCandidate> {
  const res = await call(`/api/measures/candidates/${encodeURIComponent(id)}/approve`, { method: "POST", json: body ?? {} });
  return (await res.json()) as MeasureCandidate;
}

/** Owner-only: dismiss a candidate measure definition from the review queue. */
export async function dismissMeasureCandidate(id: string, body?: MeasureCandidateDismiss): Promise<MeasureCandidate> {
  const res = await call(`/api/measures/candidates/${encodeURIComponent(id)}/dismiss`, { method: "POST", json: body ?? {} });
  return (await res.json()) as MeasureCandidate;
}

/** How the Ask has been doing per day: answers, failures, time and steps (the owner and the admins only). */
export function getObserved(signal?: AbortSignal): Promise<AskObserved> {
  return getSessionFresh<AskObserved>("/api/answers/observed", 30_000, signal);
}

/** Every answer feedback entry of a status, paged through whole (the server pages by 200). */
export async function getAllFeedback(filters: { kind: string; status?: string }, signal?: AbortSignal): Promise<FeedbackList> {
  let out: FeedbackList | null = null;
  for (;;) {
    const page = await getFeedback({ ...filters, offset: out?.entries.length ?? 0, limit: 200 }, signal);
    out = out ? { ...page, entries: [...out.entries, ...page.entries], offset: 0 } : page;
    if (page.entries.length === 0 || out.entries.length >= page.total) return out;
  }
}

/** Triage (the owner and the admins only). */
export async function setFeedbackStatus(id: string, status: FeedbackStatus): Promise<FeedbackEntry> {
  return (await (await call(`/api/feedback/${encodeURIComponent(id)}/status`, { method: "POST", json: { status } })).json()) as FeedbackEntry;
}

const ASK_EVENTS = new Set(["understanding", "status", "sources", "verdict", "charts", "token", "ask_person", "answer", "error"]);

/** How long the Ask's stream may say nothing at all before it counts as cut off: the server
 * sends a keep-alive every 15 s while an answer is still being worked on (operator_api.app
 * KEEP_ALIVE_SECONDS), so only a frozen or restarted server goes this long. */
export const ASK_STALL_MS = 60_000;

/** The reader's next chunk, or "stalled" when none (not even a keep-alive) came within `ms`. */
async function readOrStall<T>(reader: ReadableStreamDefaultReader<T>, ms: number): Promise<ReadableStreamReadResult<T> | "stalled"> {
  let timer: ReturnType<typeof setTimeout> | undefined;
  try {
    return await Promise.race([reader.read(), new Promise<"stalled">((done) => (timer = setTimeout(() => done("stalled"), ms)))]);
  } finally {
    clearTimeout(timer);
  }
}

/** POST /api/ask/files: the file as the request body (streamed by the browser to the server's
 * disk; any size). Answers the id the question names it by. */
export async function uploadAskFile(file: Blob, name: string, signal?: AbortSignal): Promise<{ id: string; name: string; size: number; digest: string }> {
  viewAsHeader("/api/ask/files", "POST");
  const res = await fetch(`/api/ask/files?name=${encodeURIComponent(name)}`, {
    method: "POST",
    credentials: "same-origin",
    headers: await headers({ "Content-Type": "application/octet-stream" }),
    body: file,
    signal,
  });
  if (!res.ok) throw await apiErrorFrom(res);
  return (await res.json()) as { id: string; name: string; size: number; digest: string };
}

/** DELETE /api/ask/files/<id>: take an uploaded file off. */
export async function removeAskFile(id: string): Promise<void> {
  viewAsHeader("/api/ask/files", "DELETE");
  const res = await fetch(`/api/ask/files/${encodeURIComponent(id)}`, {
    method: "DELETE",
    credentials: "same-origin",
    headers: await headers({}),
  });
  if (!res.ok && res.status !== 404) throw await apiErrorFrom(res);
}

async function* readAskStream(res: Response): AsyncGenerator<AskEvent> {
  if (!res.body) throw new ApiError(res.status, "stream_interrupted");
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  const parser = new SseParser();
  let finished = false;
  try {
    for (;;) {
      const next = await readOrStall(reader, ASK_STALL_MS);
      if (next === "stalled") {
        // nothing at all (not even the server's keep-alive) for a minute: the server froze
        // or restarted under the answer; say it was cut off rather than wait for ever
        void reader.cancel().catch(() => undefined);
        yield { event: "error", data: { code: "stream_interrupted", message: "" } };
        return;
      }
      const { value, done } = next;
      const raws = done ? parser.end() : parser.push(value);
      for (const raw of raws) {
        if (!ASK_EVENTS.has(raw.event)) continue;
        let data: unknown;
        try {
          data = JSON.parse(raw.data);
        } catch {
          yield { event: "error", data: { code: "stream_interrupted", message: "" } };
          return;
        }
        if (!data || typeof data !== "object") {
          yield { event: "error", data: { code: "stream_interrupted", message: "" } };
          return;
        }
        if (raw.event === "answer" || raw.event === "error") finished = true;
        yield { event: raw.event, data } as AskEvent;
        if (finished) return;
      }
      if (done) break;
    }
  } finally {
    reader.releaseLock();
  }
  if (!finished) yield { event: "error", data: { code: "stream_interrupted", message: "" } };
}

/**
 * POST /api/ask and yield typed events as they arrive. Unknown event names
 * are dropped; malformed data or a stream that ends without an answer
 * becomes an `error` event so the UI never shows half-parsed content.
 */
export async function* ask(req: AskRequest, signal?: AbortSignal): AsyncGenerator<AskEvent> {
  viewAsHeader("/api/ask", "POST");
  askChatsKept.clear();
  const res = await fetch("/api/ask", {
    method: "POST",
    credentials: "same-origin",
    headers: await headers({ "Content-Type": "application/json", Accept: "text/event-stream" }),
    body: JSON.stringify(req),
    signal,
  });
  if (!res.ok) throw await apiErrorFrom(res);
  yield* readAskStream(res);
}

/**
 * GET /api/ask/runs/{conversation_id}/stream: reattach to an in-flight (or just-finished)
 * Ask run on the server and yield its snapshot plus live SSE events.
 */
export async function* attachAskRun(conversationId: string, signal?: AbortSignal): AsyncGenerator<AskEvent> {
  const path = `/api/ask/runs/${encodeURIComponent(conversationId)}/stream`;
  const as = viewAsHeader(path, "GET");
  const res = await fetch(path, {
    method: "GET",
    credentials: "same-origin",
    headers: await headers({ Accept: "text/event-stream", ...as }),
    signal,
  });
  if (!res.ok) throw await apiErrorFrom(res);
  yield* readAskStream(res);
}

/**
 * POST /api/ask/runs/{conversation_id}/stop: explicitly cancel an in-flight Ask run.
 */
export async function stopAskRun(conversationId: string): Promise<AskRunStop> {
  const path = `/api/ask/runs/${encodeURIComponent(conversationId)}/stop`;
  viewAsHeader(path, "POST");
  const res = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: await headers({ Accept: "application/json" }),
  });
  if (!res.ok) throw await apiErrorFrom(res);
  return (await res.json()) as AskRunStop;
}

/**
 * POST /api/ask/runs/{conversation_id}/answer: answer the question the running Ask asked
 * (an option's index or the person's own words); the same run goes on from it. A question
 * no longer waiting comes back as its outcome (409), never thrown.
 */
export async function answerAskPerson(conversationId: string, reply: AskPersonReply): Promise<AskPersonAnswered> {
  const path = `/api/ask/runs/${encodeURIComponent(conversationId)}/answer`;
  viewAsHeader(path, "POST");
  const res = await fetch(path, {
    method: "POST",
    credentials: "same-origin",
    headers: await headers({ "Content-Type": "application/json", Accept: "application/json" }),
    body: JSON.stringify(reply),
  });
  if (res.status === 409) return (await res.json()) as AskPersonAnswered;
  if (!res.ok) throw await apiErrorFrom(res);
  return (await res.json()) as AskPersonAnswered;
}

export type { AskActiveRun };

/**
 * GET /api/ask/optionality: dynamic Ask modes, slash commands, playbooks/skills,
 * MCP source scopes, and display formats permitted for the current reader.
 */
export async function askOptionality(department?: string, signal?: AbortSignal): Promise<AskOptionalityCatalog> {
  const qs = department ? `?department=${encodeURIComponent(department)}` : "";
  const path = `/api/ask/optionality${qs}`;
  return getSessionFresh<AskOptionalityCatalog>(path, 120_000, signal);
}

/**
 * POST /api/ask/optionality/resolve: expand an Ask slash command / optionality bundle.
 */
export async function resolveAskOptionality(
  req: AskOptionalityResolveRequest,
  signal?: AbortSignal,
): Promise<AskOptionalityResolution> {
  viewAsHeader("/api/ask/optionality/resolve", "POST");
  const res = await fetch("/api/ask/optionality/resolve", {
    method: "POST",
    credentials: "same-origin",
    headers: await headers({ "Content-Type": "application/json", Accept: "application/json" }),
    body: JSON.stringify(req),
    signal,
  });
  if (!res.ok) throw await apiErrorFrom(res);
  return (await res.json()) as AskOptionalityResolution;
}

// ---- the work log (operator_api.work_log): everything you did or received, in one place ----

export interface WorkLogFilters {
  q?: string;
  kind?: WorkLogKind;
  record?: string;
  thread?: string;
  case_id?: string;
  pinned?: boolean;
  waiting?: boolean;
  everyone?: boolean;
  offset?: number;
  limit?: number;
}

/** Your work log, newest first (the owner may ask for everyone's). */
export function workLogPath(filters: WorkLogFilters = {}): string {
  const q = new URLSearchParams();
  for (const [k, v] of Object.entries(filters)) if (v !== undefined && v !== "" && v !== false) q.set(k, String(v));
  const tail = q.toString();
  return `/api/work-log${tail ? `?${tail}` : ""}`;
}
export function getWorkLog(filters: WorkLogFilters = {}, signal?: AbortSignal, ahead = false): Promise<WorkLogPage> {
  return getFresh<WorkLogPage>(workLogPath(filters), 20_000, signal, ahead);
}

/** The time the Workbench saved you each week (the owner may ask for everyone's): an estimate with its method. */
/** Your autopilot scorecard per day: prepared, accepted, edited, rejected. */
export function getAutopilotDays(days = 14, signal?: AbortSignal, ahead = false): Promise<AutopilotScorecard> {
  return getFresh<AutopilotScorecard>(`/api/work-log/autopilot-days?days=${days}`, 30_000, signal, ahead);
}

/** The Trust page: freshness, answer scores, alert precision, autopilot, switches. */
export function getTrust(signal?: AbortSignal): Promise<TrustPage> {
  const before = writesSent;
  const read = getJson<TrustPage>("/api/trust", signal);
  read.then((got) => {
    if (writesSent === before) writeSessionFresh("/api/trust", got);
  }, () => undefined);
  return read;
}

export function getTimeSaved(everyone = false, signal?: AbortSignal): Promise<TimeSaved> {
  return getSessionFresh<TimeSaved>(`/api/time-saved${everyone ? "?everyone=true" : ""}`, 30_000, signal);
}

const threadPath = (thread: string) => `/api/work-log/threads/${thread.split("/").map(encodeURIComponent).join("/")}`;

/** One of your threads and what continuing it reopens. Pass `fresh = true` to bypass the 30s client cache. */
export function getWorkThread(thread: string, signal?: AbortSignal, fresh = false): Promise<WorkLogThread> {
  return fresh
    ? getJson<WorkLogThread>(threadPath(thread), signal)
    : getFresh<WorkLogThread>(threadPath(thread), 30_000, signal);
}

/** Hover-prefetch a conversation thread so switching chats in the Ask sidebar opens instantaneously. */
export function prefetchWorkThread(thread: string): void {
  if (!thread || shouldSkipPrefetch()) return;
  warmFreshJson(threadPath(thread), 30_000);
}

// Hot-tier cache for the unfiltered Ask chats list (per session and view-as, dropped on sign-out,
// door change, refused session, any write, or a new Ask question): 2nd-visit Ask paints the rail
// at once and revalidates quietly in the background without blocking `ready`.
const askChatsKept = new Map<string, AskChats>();
const askChatsRefreshing = new Set<string>();
const askChatsPrefetchedAt = new Map<string, { at: number; writes: number }>();
onSessionReset(() => {
  askChatsKept.clear();
  askChatsRefreshing.clear();
  askChatsPrefetchedAt.clear();
});

/** Quietly warm unfiltered Ask chats on hover/focus intent without disturbing active reads. */
function prefetchAskChats(): Promise<void> {
  const key = readKey("/api/ask/chats");
  const pref = askChatsPrefetchedAt.get(key);
  if (askChatsKept.has(key) && pref && pref.writes === writesSent && Date.now() - pref.at < 30_000) {
    return Promise.resolve();
  }
  const stored = readSessionFreshEntry<AskChats>("/api/ask/chats", 60_000);
  if (stored) {
    askChatsKept.set(key, stored.got);
    askChatsPrefetchedAt.set(key, { at: stored.at, writes: writesSent });
    return Promise.resolve();
  }
  const slotKey = readKey("/api/ask/chats");
  if (prefetchActive.has(slotKey) || prefetchActive.size >= PREFETCH_MAX_INFLIGHT) {
    return Promise.resolve();
  }
  const ctl = new AbortController();
  prefetchActive.set(slotKey, ctl);
  const before = writesSent;
  return shared(`chats ${key}`, (s) => getJson<AskChats>("/api/ask/chats", s, true), ctl.signal)
    .then((got) => {
      if (writesSent === before && key === readKey("/api/ask/chats")) {
        askChatsKept.set(key, got);
        askChatsPrefetchedAt.set(key, { at: Date.now(), writes: before });
        writeSessionFresh("/api/ask/chats", got);
      }
    })
    .catch(() => undefined)
    .finally(() => {
      if (prefetchActive.get(slotKey) === ctl) prefetchActive.delete(slotKey);
    });
}

/** Synchronous peek of the unfiltered Ask chats list (in-memory or principal-scoped sessionStorage). */
export function peekAskChats(): AskChats | undefined {
  const key = readKey("/api/ask/chats");
  const hit = askChatsKept.get(key);
  if (hit) return hit;
  if (isSsrHydratingInBrowser()) return undefined;
  const stored = readSessionFreshEntry<AskChats>("/api/ask/chats", 60_000);
  if (stored) {
    askChatsKept.set(key, stored.got);
    return stored.got;
  }
  return undefined;
}

/** Your Ask conversations, pinned first then the most recent; ``q`` searches their names and questions. */
export async function getAskChats(q?: string, signal?: AbortSignal): Promise<AskChats> {
  const trimmed = q?.trim() ?? "";
  if (trimmed) {
    return getJson<AskChats>(`/api/ask/chats?q=${encodeURIComponent(trimmed)}`, signal);
  }
  const key = readKey("/api/ask/chats");
  const hit = askChatsKept.get(key);
  if (hit) {
    const pref = askChatsPrefetchedAt.get(key);
    if (pref && pref.writes === writesSent && Date.now() - pref.at < 30_000) {
      // Freshly prefetched moments ago: serve cleanly across all mounted consumers until TTL/write
      return hit;
    }
    if (!askChatsRefreshing.has(key)) {
      askChatsRefreshing.add(key);
      const before = writesSent;
      void getJson<AskChats>("/api/ask/chats", undefined, true)
        .then(
          (fresh) => {
            if (writesSent === before && key === readKey("/api/ask/chats")) {
              askChatsKept.set(key, fresh);
              writeSessionFresh("/api/ask/chats", fresh);
            }
          },
          () => undefined,
        )
        .finally(() => askChatsRefreshing.delete(key));
    }
    return hit;
  }
  const stored = readSessionFreshEntry<AskChats>("/api/ask/chats", 60_000);
  if (stored) {
    askChatsKept.set(key, stored.got);
    return stored.got;
  }
  const before = writesSent;
  const got = await shared(`chats ${key}`, (s) => getJson<AskChats>("/api/ask/chats", s), signal);
  if (writesSent === before && key === readKey("/api/ask/chats")) {
    askChatsKept.set(key, got);
    writeSessionFresh("/api/ask/chats", got);
  }
  return got;
}

/** Start a warm Ask session when the person opens or focuses the Ask box (throttled per tab). */
const WARM_ASK_COOLDOWN_MS = 30_000;
let lastWarmAskAt = 0;
let warmAskRefused = false;

export function resetWarmAsk(): void {
  lastWarmAskAt = 0;
  warmAskRefused = false;
}
onSessionReset(resetWarmAsk);

export function warmAsk(): void {
  if (warmAskRefused) return;
  const now = Date.now();
  if (now - lastWarmAskAt < WARM_ASK_COOLDOWN_MS) return;
  lastWarmAskAt = now;
  void (async () => {
    try {
      viewAsHeader("/api/ask/warm", "POST");
      const res = await fetch("/api/ask/warm", { method: "POST", credentials: "same-origin", headers: await headers({}) });
      if (res.status === 403 || res.status === 405) warmAskRefused = true;
      // Release the HTTP/2 stream & response buffer immediately (body is not needed on focus warm-up).
      void res.body?.cancel();
    } catch { // guard-ok: best-effort session warm-up on focus, never disrupts typing
      return;
    }
  })();
}

/** Rename, pin or delete one of your Ask conversations; your chats list after. */
export async function updateAskChat(conversationId: string, body: AskChatUpdate): Promise<AskChats> {
  const key = readKey("/api/ask/chats");
  const got = (await (await call(`/api/ask/chats/${encodeURIComponent(conversationId)}`, { method: "POST", json: body })).json()) as AskChats;
  if (key === readKey("/api/ask/chats")) askChatsKept.set(key, got);
  return got;
}

export interface AskThreadShareItem {
  id: string;
  conversation_id: string;
  recipient_key: string;
  recipient_email: string;
  recipient_name: string;
  note?: string | null;
  shared_at: string;
}

export interface AskThreadSharesData {
  shares: AskThreadShareItem[];
}

export interface AskSharedChatItem {
  id: string;
  conversation_id: string;
  title: string;
  named: boolean;
  questions: number;
  last_at: string;
  owner_name: string;
  note?: string | null;
  shared_at: string;
}

export interface AskSharedChatsData {
  available: boolean;
  chats: AskSharedChatItem[];
}

/** Active shares you created for one of your Ask conversations. */
export function getAskChatShares(conversationId: string, signal?: AbortSignal): Promise<AskThreadSharesData> {
  return getJson<AskThreadSharesData>(`/api/ask/chats/${encodeURIComponent(conversationId)}/shares`, signal);
}

/** Share one of your Ask conversations with a colleague (ACL-checked on every read). */
export async function shareAskChat(
  conversationId: string,
  body: { to: string; note?: string | null },
): Promise<AskThreadSharesData> {
  const res = await call(`/api/ask/chats/${encodeURIComponent(conversationId)}/share`, { method: "POST", json: body });
  return (await res.json()) as AskThreadSharesData;
}

/** Revoke a colleague's access to one of your shared Ask conversations. */
export async function revokeAskChatShare(
  conversationId: string,
  recipientKey: string,
): Promise<AskThreadSharesData> {
  const res = await call(
    `/api/ask/chats/${encodeURIComponent(conversationId)}/share/${encodeURIComponent(recipientKey)}`,
    { method: "DELETE" },
  );
  return (await res.json()) as AskThreadSharesData;
}

/** Ask conversations colleagues have shared with you. */
export function getSharedAskChats(signal?: AbortSignal): Promise<AskSharedChatsData> {
  return getJson<AskSharedChatsData>("/api/ask/shared", signal);
}

/** Name, pin, attach to a case or close one of your threads. */
export async function organiseWorkThread(thread: string, body: WorkLogOrganise): Promise<WorkLogThread> {
  return (await (await call(threadPath(thread), { method: "POST", json: body })).json()) as WorkLogThread;
}

/** A Save or Unsave, kept in your work log as well as this browser. */
export async function logSaved(body: WorkLogSave): Promise<void> {
  await call("/api/work-log/saved", { method: "POST", json: body });
}

// ---- memory: what the Workbench remembers about you (yours only) ----

/** Your standing instructions, preferences, commitments and facts, newest first. */
export function getMemory(signal?: AbortSignal): Promise<MemoryItems> {
  // Home's commitments and the record page's memory both ask: one read, kept PANE_REUSE_MS (a write drops it)
  return getPaneRead<MemoryItems>("/api/memory", signal);
}

/** The people you work with most and your conversations going, from your own mailbox. */
export function getMemoryPeople(signal?: AbortSignal, ahead = false): Promise<MemoryPeople> {
  return getFresh<MemoryPeople>("/api/memory/people", 30_000, signal, ahead);
}

/** Keep something in your own words, or correct one of your items (id). */
export async function saveMemory(body: MemorySave, id?: number): Promise<MemoryItem> {
  const res = id
    ? await call(`/api/memory/${id}`, { method: "PUT", json: body })
    : await call("/api/memory", { method: "POST", json: body });
  return (await res.json()) as MemoryItem;
}

/** One of your commitments done: it leaves Today and your memory; your log keeps it. */
export async function doneMemory(id: number): Promise<void> {
  await call(`/api/memory/${id}/done`, { method: "POST" });
}

/** Forget one of your items: it is not used again, and not learned again unseen. */
export async function forgetMemory(id: number): Promise<void> {
  await call(`/api/memory/${id}`, { method: "DELETE" });
}

// ---- insights: your dashboard (built-in team, org and customer views, and what you pinned) ----

/** The insights you may see: the built-ins, then the ones you pinned or saved. */
export function getInsights(signal?: AbortSignal): Promise<InsightList> {
  return getSessionFresh<InsightList>("/api/insights", 60_000, signal);
}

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
let insightsPrefetched: { as: string; idsKey: string; at: number; writes: number; lines: InsightsLine[] } | null = null;
const INSIGHTS_PREFETCH_TTL_MS = 60_000;
onSessionReset(() => {
  insightsKept.clear();
  insightsPrefetched = null;
});
const insightsKeptKey = () => viewingAs()?.key ?? "";
export function keptInsights(): { list: InsightList; tiles: Record<string, InsightResult> } | undefined {
  return insightsKept.get(insightsKeptKey());
}
export function keepInsights(list: InsightList, tiles: Record<string, InsightResult>): void {
  insightsKept.set(insightsKeptKey(), { list, tiles });
}

/** The whole dashboard in ONE request: `on` gets each line as it arrives (the list, then every
 * chart as it was read). Each chart was checked for your access on its own, server side.
 * The request belongs to the dashboard, not to the page showing it: leaving the page (or the
 * page reading again) only stops listening, the stream is never cancelled; a page opened while
 * it runs gets the lines already read, then the rest. It stops only when the session ends. */
interface InsightsRun {
  as: string;
  idsKey: string;
  lines: InsightsLine[];
  listeners: Set<(line: InsightsLine) => void>;
  result: Promise<void>;
  ctl: AbortController;
  over: boolean;
}
let insightsRun: InsightsRun | null = null;
onSessionReset(() => {
  insightsRun?.ctl.abort();
  insightsRun = null;
});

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
      if ("list" in got) {
        seedFresh("/api/insights", got.list, 60_000);
        writeSessionFresh("/api/insights", got.list);
      } else if (got.result) {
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
  const as = viewingAs()?.key ?? "";
  const idsKey = ids !== undefined ? ids.join(",") : "*";
  let run = insightsRun;
  if (!run || run.over || run.as !== as || run.idsKey !== idsKey) {
    const background = forceBackground || keptInsights() !== undefined;
    const made: InsightsRun = { as, idsKey, lines: [], listeners: new Set(), result: Promise.resolve(), ctl: new AbortController(), over: false };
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
  if (as) return Promise.resolve();
  const idsKey = ids !== undefined ? ids.join(",") : "*";
  if (insightsPrefetched && insightsPrefetched.as === as && insightsPrefetched.idsKey === idsKey && insightsPrefetched.writes === writesSent && Date.now() - insightsPrefetched.at < INSIGHTS_PREFETCH_TTL_MS) {
    return Promise.resolve();
  }
  const before = writesSent;
  const run = startInsightsRun(true, ids);
  return run.result
    .then(() => {
      if (writesSent !== before || (viewingAs()?.key ?? "") !== as) return;
      let list: InsightList | null = null;
      const tiles: Record<string, InsightResult> = {};
      for (const line of run.lines) {
        if ("list" in line) list = line.list;
        else if (line.result) tiles[line.id] = line.result;
      }
      if (list) {
        keepInsights(list, tiles);
        insightsPrefetched = { as, idsKey, at: Date.now(), writes: before, lines: [...run.lines] };
      }
    })
    .catch(() => undefined);
}

export function streamInsights(on: (line: InsightsLine) => void, signal?: AbortSignal, ids?: readonly string[], force = false): Promise<void> {
  if (signal?.aborted) return Promise.reject(signal.reason ?? new DOMException("aborted", "AbortError"));
  const as = viewingAs()?.key ?? "";
  const idsKey = ids !== undefined ? ids.join(",") : "*";
  if (!force && insightsPrefetched && insightsPrefetched.as === as && insightsPrefetched.idsKey === idsKey && insightsPrefetched.writes === writesSent && Date.now() - insightsPrefetched.at < INSIGHTS_PREFETCH_TTL_MS) {
    for (const line of insightsPrefetched.lines) on(line);
    return Promise.resolve();
  }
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
        resolve();
      },
      (e) => {
        signal?.removeEventListener("abort", stop);
        r.listeners.delete(on);
        reject(e);
      },
    );
  });
}

/** One step of "why did this change": what was read, its rows, and the best answer so far (stopping
 * after any step leaves a true answer). A step that could not be read has `error` and ends it. */
export type WhyRank = { dimension: string | null; parts: string | null; parts_for_half: string | null; top_part: string | null; top_change: string | null; top_share_of_change_pct: string | null; whole_change: string | null; unknown_parts: string | null; concentration_pct: string | null; [unit: string]: string | null };
export type WhyAsk = { drill?: string; period?: string; against?: string; filter?: Record<string, string | string[]> };
export type WhyStep = { step: number; of: number; says: string; period?: string; columns?: string[]; rows?: (string | null)[][]; ranking?: WhyRank[]; answer: string; error?: { code: string; message?: string; status: number } };

/** Stream the steps of a measure tile's "why did this change"; abort `signal` to stop early (Answer now). */
export async function streamWhy(id: string, on: (step: WhyStep) => void, signal?: AbortSignal, ask: WhyAsk = {}): Promise<void> {
  const q = new URLSearchParams();
  if (ask.drill) q.set("drill", ask.drill);
  if (ask.period) q.set("period", ask.period);
  if (ask.against) q.set("against", ask.against);
  if (ask.filter) q.set("filter", JSON.stringify(ask.filter));
  const res = await call(`/api/insights/${encodeURIComponent(id)}/why${q.size ? `?${q}` : ""}`, { signal });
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
      if (line) on(JSON.parse(line) as WhyStep);
    }
  };
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    feed(dec.decode(value, { stream: true }));
  }
  feed(dec.decode() + "\n");
}

/** Callback for a stored value during Refresh; may also carry `onFilling` for 425 warm-up. */
export type InsightStoredHandler = ((old: InsightResult) => void) & { onFilling?: () => void };

/** Polite retry window (visible time) while a cold insight warms after a deploy. */
export const INSIGHT_FILL_WINDOW_MS = 90_000;
const INSIGHT_FILL_DELAYS_MS = [1500, 2000, 2500, 3000] as const;

/** Polite backoff delay (1.5s -> 3s) between 425 insight_filling polls. */
export function insightFillDelay(attempt: number): number {
  const idx = Math.max(0, Math.min(attempt, INSIGHT_FILL_DELAYS_MS.length - 1));
  return INSIGHT_FILL_DELAYS_MS[idx];
}

/** One insight as you read it (kept from your read of the last few minutes; `again`: read
 * now): its statement, rows, chart and the people they name. */
export async function getInsight(id: string, signal?: AbortSignal, again = false, onStored?: InsightStoredHandler): Promise<InsightResult> {
  // the server never reads a tile in a normal dashboard load: a stored value comes back at once
  // with its read time; one with nothing stored yet says so (425, `insight_filling`) while its
  // read runs in the background. A tile Refresh (`again=true` with `onStored`) draws the stored
  // value at once and polls until a newer one is stored. An explicit live run (`again=true`
  // without `onStored`, such as Triggers/Accuracy "Run now") passes `live=true` so the server
  // executes the query live and returns the fresh result immediately with true elapsed latency.
  const basePath = `/api/insights/${encodeURIComponent(id)}`;
  if (!again) {
    const cached = peekFresh<InsightResult>(basePath) ?? peekSessionFresh<InsightResult>(basePath, 60_000);
    if (cached) return cached;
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
    try {
      const query = live ? "?again=true&live=true" : refreshing ? "?again=true" : "";
      const path = `${basePath}${query}`;
      const fetchOne = (s?: AbortSignal) => (background ? quietly(() => getJson<InsightResult>(path, s)) : getJson<InsightResult>(path, s));
      const got = await (!refreshing && !live ? shared(`insight ${readKey(basePath)}`, fetchOne, signal) : fetchOne(signal));
      if (live || !again || !got.read_at || (old !== undefined && got.read_at !== old)) {
        seedFresh(basePath, got, 60_000);
        writeSessionFresh(basePath, got);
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
    if (document.hidden) return;   // resumes on visibilitychange
    arm();
  });
}
const INSIGHT_FILL_POLL_MS = 3000;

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
export function getInsightPages(signal?: AbortSignal): Promise<{ pages: InsightAnswerPageOut[] }> {
  return getFresh<{ pages: InsightAnswerPageOut[] }>("/api/insights/pages", 30_000, signal);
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

/** What your scheduled insights found that came to you (counts only; open one to read it live). */
export function getInsightNews(signal?: AbortSignal): Promise<InsightNewsList> {
  return getSessionFresh<InsightNewsList>("/api/insight-news", 30_000, signal);
}

/** Put one away: it leaves Home. */
export async function putAwayInsightNews(runId: string): Promise<void> {
  await call(`/api/insight-news/${encodeURIComponent(runId)}/seen`, { method: "POST" });
}

// ---- templates: your own saved templates, and those shared with you ----

/** Your templates and those shared with you or a role of yours, with the types, fields and roles. */
export function getTemplates(signal?: AbortSignal, docType?: TemplateDocType): Promise<TemplateList> {
  return getFresh<TemplateList>(`/api/templates${docType ? `?doc_type=${encodeURIComponent(docType)}` : ""}`, 30_000, signal);
}

/** The questionnaire answers we gave that any customer may get, ranked against `question`;
 * answered `reading` while your first read of it goes on, asked again until it is there. */
export function getAnswerBank(question?: string, signal?: AbortSignal): Promise<DocList> {
  const q = (question ?? "").trim();   // whole: the server takes a question up to QUESTION_MAX
  return getRead<DocList>(`/api/templates/answer-bank${q ? `?question=${encodeURIComponent(q)}` : ""}`, signal);
}

/** Save a new template, or change one of yours (id). */
export async function saveTemplate(body: TemplateSave, id?: number): Promise<Template> {
  const res = id
    ? await call(`/api/templates/${id}`, { method: "PUT", json: body })
    : await call("/api/templates", { method: "POST", json: body });
  return (await res.json()) as Template;
}

export async function deleteTemplate(id: number): Promise<void> {
  await call(`/api/templates/${id}`, { method: "DELETE" });
}

/** A draft's text with the record's exact values as placeholders; nothing is saved. */
export async function proposeTemplate(text: string, record?: string | null): Promise<TemplateProposal> {
  return (await (await call("/api/templates/propose", { method: "POST", json: { text, record: record || null } })).json()) as TemplateProposal;
}

/** A template filled from a record you can read; nothing is sent. */
export async function fillTemplate(id: number, record?: string | null): Promise<TemplateFilled> {
  return (await (await call(`/api/templates/${id}/fill`, { method: "POST", json: { record: record || null } })).json()) as TemplateFilled;
}

/** The kinds of document learned from your own sent documents (re-learned daily). */
export function getLearnedTemplates(signal?: AbortSignal): Promise<LearnedTemplates> {
  return getFresh<LearnedTemplates>("/api/templates/learned", 60_000, signal);
}

/** The templates to offer when you start a document of this type. */
export function suggestTemplates(docType: TemplateDocType, signal?: AbortSignal): Promise<TemplateSuggestions> {
  return getFresh<TemplateSuggestions>(`/api/templates/suggest?doc_type=${encodeURIComponent(docType)}`, 30_000, signal);
}

/** Your recurring instructions ("every Monday ..."); only yours. */
export function getRecurring(signal?: AbortSignal): Promise<RecurringInstructions> {
  return getPaneRead<RecurringInstructions>("/api/instructions/recurring", signal);   // shared with the page's early read; a write drops it
}

/** Keep a recurring instruction: when it runs is read from the line on the server. */
export async function keepRecurring(body: RecurringKeep): Promise<RecurringInstruction> {
  return (await (await call("/api/instructions/recurring", { method: "POST", json: body })).json()) as RecurringInstruction;
}

/** Change one of yours: its hour, weekday or name, or pause and resume it. */
export async function changeRecurring(id: string, body: RecurringChange): Promise<RecurringInstruction> {
  return (await (await call(`/api/instructions/recurring/${encodeURIComponent(id)}`, { method: "PATCH", json: body })).json()) as RecurringInstruction;
}

/** Stop one of yours: it is deleted and never runs again. */
export async function stopRecurring(id: string): Promise<void> {
  await call(`/api/instructions/recurring/${encodeURIComponent(id)}`, { method: "DELETE" });
}

// ---- SharePoint folders & artifact upload ----

export interface SharePointFolderInfo {
  path: string;
  label: string;
  drive_id: string;
  parent_id: string;
  site: string;
  file_count: number;
  source: string;
}

export interface SharePointFoldersResponse {
  folders: SharePointFolderInfo[];
}

export interface SharePointUploadRequest {
  title: string;
  format: string;
  folder_path: string;
  create_folder_if_missing?: boolean;
  content_markdown?: string;
  artifact_id?: string;
  source_url?: string;
}

export interface SharePointUploadResponse {
  status: "uploaded" | "approval_queued";
  folder_path: string;
  filename: string;
  file_id: string;
  size_bytes: number;
  download_url: string;
  web_url?: string | null;
  draft_id?: string | null;
  upload_id?: string | null;
  assist_url?: string | null;
  create_folder_if_missing: boolean;
  folders_created?: string[];
  missing_for_live?: string[];
  message: string;
}

/** Known SharePoint document library folders for saving deliverables. */
export function getSharePointFolders(signal?: AbortSignal): Promise<SharePointFoldersResponse> {
  return getSessionFresh<SharePointFoldersResponse>("/api/sharepoint/folders", 300_000, signal);
}

/** Generate or locate an artifact file and upload to SharePoint (or queue an Assist approval draft). */
export async function uploadArtifactToSharePoint(
  body: SharePointUploadRequest,
): Promise<SharePointUploadResponse> {
  const res = await call("/api/artifacts/sharepoint-upload", { method: "POST", json: body });
  return (await res.json()) as SharePointUploadResponse;
}

export interface SpreadsheetDocumentBlock {
  type: "title" | "heading" | "text" | "fields";
  text?: string;
  cells?: string[];
}

export interface SpreadsheetPreviewSheetData {
  name: string;
  /** "document": a Read Me / notes sheet laid out as text, shown as blocks, not a table. */
  kind?: "document";
  blocks?: SpreadsheetDocumentBlock[];
  title: string;
  subtitle: string;
  headers: string[];
  rows: string[][];
  total_rows: number;
  truncated: boolean;
}

export interface SpreadsheetPreviewData {
  name: string;
  sheets: SpreadsheetPreviewSheetData[];
}

/** Parsed multi-tab preview of an Excel or CSV document made for you. */
export function getSpreadsheetPreview(
  fileId: string,
  signal?: AbortSignal,
): Promise<SpreadsheetPreviewData> {
  return getJson<SpreadsheetPreviewData>(
    `/api/instruct/files/${encodeURIComponent(fileId)}/preview`,
    signal,
  );
}

export type ReportColumnType = "text" | "id" | "integer" | "number" | "money" | "percent" | "date" | "link";

export interface ReportColumn {
  name: string;
  type: ReportColumnType;
  currency?: string | null;
  symbol?: string | null;
  total?: boolean | null;
}

/** A cell: blank, its words (a number as exact decimal text, a date as ISO) or a link. */
export type ReportCell = string | null | { text: string; url: string };

export interface ReportSection {
  name: string;
  title: string;
  note: string;
  columns: ReportColumn[];
  rows: ReportCell[][];
  totals: Record<string, string>;
  totals_note: string;
}

export interface ReportFigure {
  label: string;
  value: ReportCell | number;
  type: string;
  currency?: string | null;
  note?: string | null;
  /** Where the file's own tables hold it ("sum of Amount in Invoices"); absent: as the answer states it. */
  basis?: string | null;
}

export interface InstructReport {
  file_id: string;
  name: string;
  kind: string;
  download_url: string;
  title: string;
  subtitle: string;
  as_of?: string | null;
  figures: ReportFigure[];
  notes: { text: string; heading: boolean }[];
  sections: ReportSection[];
  charts: Record<string, unknown>[];
  sources: { item: string; records: string; as_of: string; measure: string; statement: string }[];
  summary?: string[];
  next_steps?: string[];
  /** Where the designed report is (``report_html``: one self-contained page, no script, its
   *  own content policy), when the file was made from a layout; the page frames it as it is
   *  and prints it as the PDF. */
  page_url?: string | null;
  /** The designed report as an A4 PDF, and its tables whole as a workbook. */
  pdf_url?: string | null;
  workbook_url?: string | null;
  deck_url?: string | null;
  word_url?: string | null;
}

/** The report page of a made file (its tables, charts and figures in the app, printable as PDF). */
export function reportHref(downloadUrl: string): string | null {
  const m = /^\/api\/instruct\/files\/(f_[0-9a-f]{24})$/.exec(downloadUrl || "");
  return m ? `/ask/report/${m[1]}` : null;
}

/** A document made for you as a report page: the same tables, charts, key figures and sources as the file. */
export function getInstructReport(fileId: string, signal?: AbortSignal): Promise<InstructReport> {
  return getJson<InstructReport>(`/api/instruct/files/${encodeURIComponent(fileId)}/report`, signal);
}

// ---- Predictive route data prefetcher (pointer-hover/focus intent only, capped <= 2 in flight) ----

const VIEW_AS_PREFETCH_ROUTES = new Set(["/", "/assist", "/meetings"]);
const PREFETCH_MAX_INFLIGHT = 2;
const prefetchActive = new Map<string, AbortController>();
onSessionReset(() => {
  for (const ctl of prefetchActive.values()) ctl.abort();
  prefetchActive.clear();
});

/** True when the browser indicates a metered or slow connection where background prefetching should pause. */
export function shouldSkipPrefetch(): boolean {
  if (typeof navigator === "undefined") return false;
  const conn = (navigator as unknown as { connection?: { saveData?: boolean; effectiveType?: string } }).connection;
  if (!conn) return false;
  if (conn.saveData) return true;
  return conn.effectiveType === "slow-2g" || conn.effectiveType === "2g";
}

function warmSessionJson(path: string, ttlMs: number): void {
  if (peekSessionFresh(path, ttlMs) !== undefined) return;
  const k = readKey(path);
  if (prefetchActive.has(k) || prefetchActive.size >= PREFETCH_MAX_INFLIGHT) return;
  const ctl = new AbortController();
  prefetchActive.set(k, ctl);
  void getSessionFresh(path, ttlMs, ctl.signal, true)
    .catch(() => undefined)
    .finally(() => {
      if (prefetchActive.get(k) === ctl) prefetchActive.delete(k);
    });
}

/** Quietly warm lightweight cached GET APIs for a nav route on explicit hover/focus intent
 * (`X-PLX-Ahead: 1`, strictly capped at <= 2 concurrent requests, never calling heavy/425 endpoints). */
function warmFreshJson(path: string, ttlMs: number): void {
  if (shouldSkipPrefetch() || peekFresh(path) !== undefined) return;
  const k = readKey(path);
  if (prefetchActive.has(k) || prefetchActive.size >= PREFETCH_MAX_INFLIGHT) return;
  const ctl = new AbortController();
  prefetchActive.set(k, ctl);
  void getFresh(path, ttlMs, ctl.signal, true)
    .catch(() => undefined)
    .finally(() => {
      if (prefetchActive.get(k) === ctl) prefetchActive.delete(k);
    });
}

function warmPaneJson(path: string): void {
  if (shouldSkipPrefetch() || peekPane(path) !== undefined) return;
  const k = readKey(path);
  if (prefetchActive.has(k) || prefetchActive.size >= PREFETCH_MAX_INFLIGHT) return;
  const ctl = new AbortController();
  prefetchActive.set(k, ctl);
  void getPaneRead(path, ctl.signal, true)
    .catch(() => undefined)
    .finally(() => {
      if (prefetchActive.get(k) === ctl) prefetchActive.delete(k);
    });
}

/** Quietly warm a source email/Teams/SharePoint/record preview on hover/focus intent. */
export function prefetchSource(handle: string | null | undefined): void {
  if (!handle || handle.length < 3 || handle.length > 2000) return;
  warmFreshJson(sourceReadPath(handle, 0), 60_000);
}

/** Quietly warm a meeting prep brief on hover/focus intent. */
export function prefetchMeetingBrief(type: string, id: string): void {
  if (!type || !id || !BRIEF_TYPES.includes(type)) return;
  warmFreshJson(meetingBriefPath(type, id), 60_000);
}

/** Quietly warm a Meetings secondary tab on hover/focus intent. */
export function prefetchMeetingsTab(view: "upcoming" | "weekly" | "follow-ups", person?: string | null): void {
  if (shouldSkipPrefetch()) return;
  if (view === "upcoming") {
    warmSessionJson("/api/brief/meetings", 60_000);
  } else if (view === "weekly") {
    warmFreshJson("/api/brief/weekly", 60_000);
  } else if (view === "follow-ups") {
    warmFreshJson(myActionItemsPath(person), 30_000);
  }
}

/** Quietly warm a recorded meeting follow-up page on hover/focus intent. */
export function prefetchMeetingFollowUp(meetingId: string): void {
  if (!meetingId) return;
  warmFreshJson(meetingFollowUpPath(meetingId), 30_000);
}

/** Quietly warm an Assist secondary tab on hover/focus intent (primary read only to avoid speculative fan-out). */
export function prefetchAssistTab(tab: string): void {
  if (shouldSkipPrefetch()) return;
  switch (tab) {
    case "suggestions":
      if (peekFresh("/api/suggestions") === undefined) {
        void getSuggestions(undefined, true).catch(() => undefined);
      }
      break;
    case "workflows":
      warmSessionJson("/api/assist/workflows", 30_000);
      break;
    case "memory":
      warmPaneJson("/api/memory");
      break;
    case "log":
      warmFreshJson(workLogPath({ limit: 80 }), 20_000);
      break;
    case "actions":
      warmFreshJson("/api/actions/log", 20_000);
      break;
    case "scorecard":
      warmFreshJson("/api/work-log/autopilot-days?days=14", 30_000);
      break;
    case "audit":
      warmFreshJson("/api/autopilot/audit", 20_000);
      break;
    case "switches":
      warmFreshJson("/api/autopilot", AUTOPILOT_REUSE_MS);
      break;
    case "automations":
      warmSessionJson("/api/assist/workflows", 30_000);
      break;
    case "history":
      warmFreshJson(workLogPath({ limit: 80 }), 20_000);
      break;
    default:
      break;
  }
}

/** Quietly warm a Team person drill-down sheet on hover/focus intent. */
export function prefetchTeamPerson(key: string): void {
  if (!key) return;
  warmFreshJson(teamPersonPath(key), 30_000);
}

/** Quietly warm a record's History tab on hover/focus intent. */
export function prefetchRecordHistory(type: string, id: string): void {
  if (!isObjectType(type) || !id || id.length > 700) return;
  warmFreshJson(historyReadPath(type, id), 30_000);
}

/** Quietly warm a record's Link Explorer neighbours on hover/focus intent. */
export function prefetchExplore(type: string, id: string): void {
  if (!isObjectType(type) || !id || id.length > 700) return;
  warmFreshJson(exploreReadPath(type, id), 30_000);
}

/** Quietly warm an order's Why panel on hover/focus intent. */
export function prefetchImpactWhy(type: string, id: string): void {
  if (!isObjectType(type) || !id || id.length > 700) return;
  warmFreshJson(impactWhyPath(type, id), 30_000);
}

/** Quietly warm a Records list view / quick filter / page on hover/focus intent. */
export function prefetchRecordList(view: string, f: RecordListRead = {}): void {
  if (!view) return;
  warmSessionJson(recordListPath(view, f), 20_000);
}

/** Quietly warm a business door page (/api/biz/page) on hover/focus intent. */
export function prefetchBizPage(kind: BizKind, key: { h?: string; chain?: string; record?: string }): void {
  warmPaneJson(bizPagePath(kind, key));
}

/** Quietly warm any internal record/order/meeting href on hover/focus intent. */
export function prefetchRecordHref(href: string | null | undefined): void {
  if (!href || shouldSkipPrefetch()) return;
  const trimmed = href.trim();
  if (!trimmed.startsWith("/")) return;
  try {
    const u = new URL(trimmed, "http://x");
    const path = u.pathname;
    const obj = /^\/object\/([A-Za-z][A-Za-z0-9_]{0,59})\/([^/]+)\/?$/.exec(path);
    if (obj) {
      prefetchRecord(obj[1], decodeURIComponent(obj[2]));
      return;
    }
    const friendly = /^\/(po|order|customer|supplier|product|batch)\/([^/]+)\/?$/.exec(path);
    if (friendly) {
      const map: Record<string, string> = {
        po: "PurchaseOrder",
        order: "SalesOrder",
        customer: "Customer",
        supplier: "Supplier",
        product: "Product",
        batch: "Batch",
      };
      prefetchFriendlyRecord(map[friendly[1]], decodeURIComponent(friendly[2]));
      return;
    }
    if (path === "/order" || path === "/account") {
      const kind = u.searchParams.get("kind") as BizKind | null;
      const h = u.searchParams.get("h") ?? undefined;
      const chain = u.searchParams.get("chain") ?? undefined;
      if (kind && (h || chain)) prefetchBizPage(kind, { h, chain });
      return;
    }
    const mtg = /^\/meetings\/([^/]+)\/?$/.exec(path);
    if (mtg) {
      prefetchMeetingFollowUp(decodeURIComponent(mtg[1]));
    }
  } catch {
    // ignore malformed href
  }
}

export function prefetchRouteData(href: string): void {
  if (shouldSkipPrefetch()) return;
  const route = href.split(/[?#]/)[0] || "/";
  if (viewingAs() && !VIEW_AS_PREFETCH_ROUTES.has(route)) return;

  // Warm only lightweight, safe endpoints on hover intent; never speculatively fan out
  // heavy payloads (/api/home/needs, /api/ops/status 103 KB, /api/insights/all/stream, /api/team,
  // /api/trust, /api/data-health) for nav links the user may never click.
  switch (route) {
    case "/ask":
      void prefetchAskChats();
      break;
    case "/assist":
      warmSessionJson("/api/assist/jobs", 30_000);
      break;
    case "/insights":
      warmSessionJson("/api/insights", 60_000);
      break;
    case "/artifacts":
      warmSessionJson("/api/sharepoint/folders", 300_000);
      break;
    case "/quality":
      warmSessionJson("/api/records/list?view=batches&q=&offset=0&facets=true&sort=realized_date&direction=desc", 20_000);
      break;
    case "/meetings":
      warmSessionJson("/api/brief/meetings", 60_000);
      break;
    default:
      break;
  }
}

/** Prepare the record updates a PO's mail supports (by key, as `/api/po/mine` or `/api/po/lifecycle`
 * listed them): each becomes a prepared change you confirm on its card. Nothing is written here. */
export async function preparePoUpdates(keys: string[]): Promise<{ results: { key: string; prepared_id?: string | null; error?: string | null }[] }> {
  return (await (await call("/api/po/updates/prepare", { method: "POST", json: { keys } })).json()) as {
    results: { key: string; prepared_id?: string | null; error?: string | null }[];
  };
}

// ---- Draft quotes (operator_api/quote_api.py): the person's own working quotes ----------------

/** One tier of a quote option as the server figured it (Decimal strings, never re-computed here). */
export type QuoteTier = {
  quantity: string; price: string | null; price_basis?: string | null;
  revenue_cad?: string | null; cost_cad?: string | null; margin_cad?: string | null;
  revenue_usd?: string | null; cost_usd?: string | null; margin_usd?: string | null;
  margin_pct?: string | null; making_money?: boolean | null;
  source?: { invoice?: string | null; date?: string | null; handle?: string | null } | null;
  /** The same tier at the other stated exchange rates (each named), as the server figured it. */
  at_other_rates?: { rate?: string | null; label?: string | null; margin_pct?: string | null; margin_cad?: string | null; margin_usd?: string | null; making_money?: boolean | null }[];
};
export type QuoteOptionFigures = {
  id: string; label: string; unit: string; item_code?: string | null; unit_cost_cad?: string | null;
  gaps: string[]; tiers: QuoteTier[];
};
export type QuoteFigures = {
  currency: string; rate?: string | null; selected: string; options: QuoteOptionFigures[];
  recommendation?: { option?: string | null; why?: string[] } | null;
};
export type QuoteHeadline = {
  option?: string | null; quantity?: string | null; unit?: string | null; price?: string | null;
  margin_cad?: string | null; margin_usd?: string | null; margin_pct?: string | null;
  making_money?: boolean | null; status?: string | null;
};
export type QuoteDraft = {
  id: string; status: string; version: number; updated_at?: string | null; created_at?: string | null;
  customer?: { name?: string | null; customer_code?: string | null; email?: string | null; currency?: string | null } | null;
  product?: { name?: string | null; item_code?: string | null } | null;
  assumptions: string[]; target_margin_pct?: string | number | null; selected: string;
  fx?: { rate?: string | null; label?: string | null; as_of?: string | null; basis?: string | null } | null;
  fx_other?: { rate?: string | null; label?: string | null; as_of?: string | null; basis?: string | null }[];
  evidence?: { variants_available?: { item_code?: string | null; fm_code?: string | null; name?: string | null }[] } | null;
  options: { id: string; label: string }[];
  finish?: Record<string, unknown> | null;
};
export type QuoteView = { status: string; draft: QuoteDraft; figures: QuoteFigures; headline: QuoteHeadline; change?: Record<string, unknown> | null };
export type QuoteListItem = { id: string; customer?: string | null; product?: string | null; status?: string | null; version?: number | null; updated_at?: string | null; headline?: QuoteHeadline | null };
export type QuoteList = { status: string; total: number; items: QuoteListItem[] };
/** One structured change (``quote_draft.OPS``): the server applies it and says what moved. */
export type QuoteChange = { op: string } & Record<string, unknown>;

/** Your draft quotes, newest first. */
export function getQuotes(signal?: AbortSignal): Promise<QuoteList> {
  return getFresh<QuoteList>("/api/quotes", 15_000, signal);
}

/** One draft quote with its figures now. */
export function getQuote(id: string, signal?: AbortSignal): Promise<QuoteView> {
  return getJson<QuoteView>(`/api/quotes/${encodeURIComponent(id)}`, signal);
}

/** Change a draft quote; the answer says what moved and the margin before and after. Nothing is sent. */
export async function changeQuote(id: string, changes: QuoteChange[]): Promise<QuoteView> {
  return (await (await call(`/api/quotes/${encodeURIComponent(id)}/changes`, { method: "POST", json: { changes } })).json()) as QuoteView;
}

/** What finishing a draft quote prepared: the customer's document, the email and the Business
 *  Central sales quote as prepared changes (each confirmed on its own card), the Sage lines. */
export type QuoteFinished = {
  status: string; quote_number?: string | null; valid_until?: string | null; draft_id?: string | null;
  document?: { made?: boolean; why?: string | null; name?: string | null; download_url?: string | null } | null;
  email?: { prepared?: boolean; prepared_id?: string | null; why?: string | null } | null;
  bc?: { prepared?: boolean; prepared_id?: string | null; why?: string | null } | null;
  record?: string | null;
};

/** Make the quote document and prepare the email and the BC sales quote for your confirm. Nothing is sent or written. */
export async function finishQuote(id: string, body: { to?: string[]; bc_customer?: string } = {}): Promise<QuoteFinished> {
  return (await (await call(`/api/quotes/${encodeURIComponent(id)}/finish`, { method: "POST", json: body })).json()) as QuoteFinished;
}

/** The Work focus view's words for some items: a short title, why it needs you, the choices and
 * what each leads to. Written once per item on the server under fixed copy rules (owner only). */
export type DisplayChoice = { label: string; consequence: string };
export type DisplayText = { title: string; why: string; brief?: string; choices: DisplayChoice[]; source: "model" | "rules" };
export type DisplayFacts = {
  key: string;
  kind: string;
  who?: string | null;
  channel?: string | null;
  at?: string | null;
  text?: string | null;
  said?: string | null;
  options?: { label: string; reply?: string | null }[];
};
export async function getDisplayText(items: DisplayFacts[]): Promise<Record<string, DisplayText>> {
  if (!items.length) return {};
  const res = await call("/api/work/display", { method: "POST", json: { items } });
  return ((await res.json()) as { items: Record<string, DisplayText> }).items ?? {};
}

// ---- saved-question tiles (operator_api/tiles.py): a Home or Insights tile is a question; its
// answer is the Ask model's, pinned with how it was worked out until the data it read changes.

/** A chart the answer drew, as the Ask answer carries it (drawn by components/answer-chart). */
export type TileChart = import("@/components/ask-answer-helpers").AskChart;

export type TileStatus = "new" | "wanted" | "asking" | "ready" | "failed" | "withheld";

export interface TileChanged {
  why: "data" | "access" | "asked";
  moved: string[];
  before_text?: string | null;
  before_as_of?: string | null;
  before_asked_at?: number | null;
}

export interface TileFace {
  id: string;
  /** suggested: one of the questions the reader's own notes suggest (operator_api/people_map.py) */
  kind: "default" | "mine" | "shared" | "suggested";
  question: string;
  group: string | null;
  place: "home" | "insights" | "both";
  shared_by?: string | null;
  /** a suggested tile: what about the reader's work it comes from */
  why?: string | null;
  status: TileStatus;
  text: string | null;
  charts: TileChart[];
  as_of: string | null;
  asked_at: number | null;
  note: string | null;
  changed: TileChanged | null;
  /** The answer's own check, as it ended (a tile shows only the finished state). */
  checked?: Pick<import("./checked").AnswerChecked, "state" | "against" | "why"> | null;
}

export interface TileWorking {
  queries: { about?: string | null; query?: string | null; records?: number | null; as_of?: string | null }[];
  queries_more: number;
  figures: string[];
  reasoning: string[];
  untraced: string[];
  sources: { source: string; label: string; version: string }[];
  definitions: { name?: string; text?: string }[];
}

export interface TileOpened extends TileFace {
  working?: TileWorking;
}

export interface TileBoard {
  tiles: TileFace[];
  groups: string[];
  note: string | null;
  /** why no question is suggested for the reader (null when some are) */
  suggested_note?: string | null;
  shared_decided: boolean;
}

export async function getTiles(signal?: AbortSignal): Promise<TileBoard> {
  const res = await call("/api/tiles", { signal });
  return (await res.json()) as TileBoard;
}

export async function openTile(id: string, signal?: AbortSignal): Promise<TileOpened> {
  const res = await call(`/api/tiles/${encodeURIComponent(id)}`, { signal });
  return (await res.json()) as TileOpened;
}

export async function tilesSeen(ids: string[]): Promise<{ wanted: number }> {
  const res = await call("/api/tiles/seen", { method: "POST", json: { ids } });
  return (await res.json()) as { wanted: number };
}

export async function addTile(question: string, place: "home" | "insights"): Promise<TileFace> {
  const res = await call("/api/tiles", { method: "POST", json: { question, place } });
  return (await res.json()) as TileFace;
}

export async function removeTile(id: string): Promise<void> {
  await call(`/api/tiles/${encodeURIComponent(id)}`, { method: "DELETE" });
}

export async function askTileAgain(id: string): Promise<void> {
  await call(`/api/tiles/${encodeURIComponent(id)}/again`, { method: "POST" });
}

export async function shareTile(id: string, to: string): Promise<{ shares: { recipient_key: string; recipient_name: string }[] }> {
  const res = await call(`/api/tiles/${encodeURIComponent(id)}/share`, { method: "POST", json: { to } });
  return (await res.json()) as { shares: { recipient_key: string; recipient_name: string }[] };
}
