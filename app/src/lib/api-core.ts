// The one client for operator_api (operator_api/openapi.json). Same-origin
// /api/* (Caddy in production, a Next rewrite in development). Identity is a
// Microsoft access token (Authorization: Bearer, via MSAL) in Entra mode, or
// the HttpOnly session cookie that /api/auth/dev-login sets in dev/mock mode.

import { createBatchTransport, type CachedEtag } from "./api-batch";
import { decodeCompactWire } from "./wire-codec";
export { decodeCompactWire };
import { ApiError, apiErrorFrom, incidentOf } from "./errors";
import { quiet, quietly } from "./quiet";
import { isSseHealthy, onSseInvalidation, registerFreshPeeker, rereadActive, SSE_FRESH_MS, sseInvalidationEpoch, writeEpoch } from "./use-read";
import { DOOR_HEADER, forgetAnswer, isSettledAnswer, noteAnswerHeaders, noteOwnWrite, rememberAnswer, SESSION_HEADER, writeKeepsReads } from "./read-store";
import { onSessionReset } from "./session-cache";
import { ownPath, setViewingAs, VIEW_AS_HEADER, viewingAs } from "./view-as";
import type {
  AuthConfig,
  DevLoginResponse,
  HomeNeeds,
  HomeResponse,
  Me,
  SidebarResponse,
  ViewAsPeople,
} from "./types";


export interface ApiCacheHooks {
  onWrite?: () => void;
  onAskWrite?: () => void;
  onSessionReset?: () => void;
  onSseInvalidation?: () => void;
  onFetchChange?: () => void;
  onPrincipalChange?: () => void;
  onPrincipalFirstSet?: () => void;
}
const domainCacheHooks = new Set<ApiCacheHooks>();
export function registerApiCacheHooks(hooks: ApiCacheHooks): void {
  domainCacheHooks.add(hooks);
}
// Keep the scope from request start. A late reply must neither repopulate an
// invalidated cache nor be joined by a caller that started after the change.
let principalEpoch = 0;
export function readGeneration(): string {
  return `${principalEpoch}:${sseInvalidationEpoch()}:${writeEpoch()}:${viewingAs()?.key ?? ""}`;
}

// Ask writes keep unrelated page reads. Scope the list and both layers of
// request sharing to the last mutation, including speculative route warmups.
let chatsEpoch = 0;
export function requestKey(path: string): string {
  const key = readKey(path);
  return path === "/api/ask/chats" || path.startsWith("/api/ask/chats?") ? `${chatsEpoch} ${key}` : key;
}

export function invalidateChatList(): void {
  chatsEpoch++;
  dropCachedPaths(["/api/ask/chats"]);
  for (const h of domainCacheHooks) h.onAskWrite?.();
}

let writesSent = 0;
export function getWritesSent(): number {
  return writesSent;
}
export function getBundlePrincipal(): string | null {
  return bundlePrincipal;
}
export function isPrincipalResolved(): boolean {
  return principalResolved;
}

/** The Microsoft token for a request; ``rejected``: the token the server just refused (a 401),
 *  so another one is fetched. null: none (only the person can go on). Throws an ApiError when
 *  no token could be had for now (`sign_in_unreachable`: still signed in, retry). */
type TokenProvider = (opts?: { rejected?: string | null }) => Promise<string | null>;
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
// The wait for the sign-in check is only a guard against a check that never settles (it always
// settles in `refresh`'s finally): renewing a Microsoft token on a slow network takes longer
// than 5 s, and a read sent without the token then read as a 401 "session ended".
function waitForAuthSettled(maxMs = 60_000): Promise<void> {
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

export async function headers(extra: Record<string, string>, rejected?: string | null): Promise<Record<string, string>> {
  const h: Record<string, string> = { ...extra };
  if (tokenProvider) {
    const token = await tokenProvider(rejected ? { rejected } : undefined);
    if (token) h.Authorization = `Bearer ${token}`;
  }
  return h;
}

function bearerOf(h: Record<string, string>): string | null {
  const v = h.Authorization;
  return v && v.startsWith("Bearer ") ? v.slice(7) : null;
}

/** One request with this session's identity, sent again with a new Microsoft token when
 *  the server refuses the one it carried (401; at most twice, each time with a token not yet refused): an access token can be refused while this tab
 *  still holds it (expired during a sleep, revoked, a clock that ran ahead), and that is a
 *  renewal, not the end of the session. Only a refusal of the renewed token (or no token to
 *  renew: Microsoft needs the person) is reported to the auth layer (`onUnauthorized`). A body
 *  that cannot be sent twice (a stream) is not resent. */
export async function sendWithIdentity(
  path: string,
  build: (h: Record<string, string>) => RequestInit,
  extra: Record<string, string>,
): Promise<Response> {
  // a write (or an Ask) sent while the sign-in check has not chosen cookie or token yet would go
  // without the Microsoft token and be refused: it waits for the check (reads are sent at once
  // and, if refused for that reason, sent again by `call`). The sign-in's own calls (/api/auth/:
  // the access-link redemption runs inside the check) never wait for it.
  const method = (build({}).method ?? "GET").toUpperCase();
  if (method !== "GET" && authPending && !tokenProvider && !path.startsWith("/api/auth/")) await waitForAuthSettled();
  const h = await headers(extra);
  const init = build(h);
  let res = await fetch(path, init);
  if (res.status !== 401 || !tokenProvider) return res;
  // sent with a token the server refused, or sent before the token was installed (a read that
  // left in the instant before the sign-in check set it): once more with a token it has not refused
  // (at most twice: no token -> the installed token -> a renewed one; each must be new)
  let sent = bearerOf(h);
  const resendable = !(typeof ReadableStream !== "undefined" && init.body instanceof ReadableStream);
  for (let tries = 0; resendable && res.status === 401 && tries < 2; tries++) {
    const again = await headers(extra, sent);
    const next = bearerOf(again);
    if (!next || next === sent) break;
    void res.body?.cancel?.().catch(() => undefined);
    res = await fetch(path, build(again));
    sent = next;
  }
  if (res.status === 401 && path.startsWith("/api/") && !path.startsWith("/api/auth/") && path !== "/api/me") notifyUnauthorized();
  return res;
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
  if (authPending) await waitForAuthSettled();
  const res = await sendWithIdentity(path, (h) => ({ credentials: "same-origin", signal, headers: h }), {});
  if (!res.ok) throw await apiErrorFrom(res);
  return res;
}

/** Headers for the session owner's own stream (never a view-as one): the Microsoft token
 * when Entra mode uses one, else just `extra` and the cookie. */
export function ownerStreamHeaders(extra: Record<string, string>): Promise<Record<string, string>> {
  return headers(extra);
}

/** The view-as header for a read while the owner views as someone; a write then is refused here. */
export function viewAsHeader(path: string, method: string): Record<string, string> {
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

/** Waits before a read refused with 503 `access_check_unavailable` is sent again (the server's
 *  permission inputs failed for a moment); after these it is shown as that plain, retryable notice. */
const ACCESS_CHECK_RETRY_MS = [1000, 3000];
/** A 503 whose server said when to try again (``Retry-After``: Postgres at its connection
 *  limit or not taking connections for a moment, 12-18 walk) is read again after that many
 *  seconds, at most `RETRY_AFTER_MOST_S`, as often as `ACCESS_CHECK_RETRY_MS` allows. */
const RETRY_AFTER_MOST_S = 5;
function retryAfterMs(res: Response): number | null {
  if (res.status !== 503) return null;
  const said = Number(res.headers.get("Retry-After"));
  return Number.isFinite(said) && said > 0 ? Math.min(said, RETRY_AFTER_MOST_S) * 1000 : null;
}
async function isAccessCheckUnavailable(res: Response): Promise<boolean> {
  try {
    const body = (await res.clone().json()) as { error?: { code?: unknown } };
    return body?.error?.code === "access_check_unavailable";
  } catch {
    return false;
  }
}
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

export async function call(path: string, init: RequestInit & { json?: unknown; ahead?: boolean; ifNoneMatch?: string; extraHeaders?: Record<string, string> } = {}): Promise<Response> {
  const { json, ahead, ifNoneMatch, extraHeaders, ...rest } = init;
  const method = (rest.method ?? "GET").toUpperCase();
  if (method !== "GET") {
    const keepsReads = writeKeepsReads(path);
    if (!keepsReads) {
      writesSent += 1;
      paneKept.clear();
      freshReads.clear();
      // Preserve etagCache + session ETags across writes: HTTP If-None-Match is server-validated,
      // so mutated resources return fresh 200 bodies while unaffected endpoints return 0-byte 304s.
      clearSessionFresh(undefined, false);
      // Home's bundle was read before this write: its parts no longer answer (12-09: a panel's
      // Ask read back "not asked" from the bundle composed before it)
      bundleFresh = null;
      bundleKept = null;
      bundleGiven.clear();
      for (const h of domainCacheHooks) h.onWrite?.();
    } else if (path === "/api/ask" || (path.startsWith("/api/ask/") && !path.startsWith("/api/ask/warm") && !path.startsWith("/api/ask/optionality"))) {
      invalidateChatList();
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
    const hdrs: Record<string, string> = {
      Accept: "application/json",
      ...(method === "GET" && path.startsWith("/api/") && !path.includes("/stream") ? { "X-PLX-Wire": "1" } : {}),
      ...(json !== undefined ? { "Content-Type": "application/json" } : {}),
      ...as,
      ...(ahead ? { "X-PLX-Ahead": "1" } : {}),
      ...(method === "GET" && ifNoneMatch ? { "If-None-Match": ifNoneMatch } : {}),
      ...(extraHeaders ?? {}),
    };
    const build = (h: Record<string, string>): RequestInit => ({
      credentials: "same-origin",
      ...rest,
      signal: ctl.signal,
      headers: h,
      body: json !== undefined ? JSON.stringify(json) : rest.body,
    });
    const send = () => sendWithIdentity(path, build, hdrs);
    const tokenBefore = tokenProvider !== null;
    res = await send();
    if (res.status === 401 && method === "GET" && !tokenBefore && authPending && authSettledP) {
      await waitForAuthSettled();
      if (tokenProvider) res = await send();   // sent too early for Microsoft mode: once more, with the token
    }
    if (res.status === 401 && !tokenProvider && !authPending && path.startsWith("/api/") && !path.startsWith("/api/auth/") && path !== "/api/me") {
      notifyUnauthorized();   // cookie mode: a 401 is the answer (Microsoft mode reported it in sendWithIdentity)
    }
    // the server could not check this person's access just now (its directory or Portal read
    // failed): the same read again shortly, never "no access"
    for (const wait of ACCESS_CHECK_RETRY_MS) {
      if (res.status !== 503 || method !== "GET") break;
      const after = (await isAccessCheckUnavailable(res)) ? wait : retryAfterMs(res);
      if (after === null) break;
      void res.body?.cancel?.().catch(() => undefined);
      await new Promise((r) => setTimeout(r, after));
      if (ctl.signal.aborted) break;
      res = await send();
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
export function getShared<T>(path: string, signal?: AbortSignal): Promise<T> {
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
const paneKept = new Map<string, { at: number; got: unknown; sseEpoch: number }>();
onSessionReset(() => paneKept.clear());

// Short-lived in-memory GET cache + in-flight deduplication across route switches and concurrent
// components (Sidebar + Home + Assist + Insights). Scoped by `readKey(path)` (includes viewingAs),
// invalidated immediately on any non-GET write (`writesSent`), SSE invalidation (`cycle`/`mine`/`door`),
// and sign-out (`onSessionReset`), and never caches unsettled (`reading: true` / `stale_since`) responses.
const FRESH_KEPT_MOST = 128;
const SSE_EXTENDED_FRESH_MS = 120_000;
const freshReads = new Map<string, { at: number; ttl: number; got: unknown; sseEpoch: number }>();
// In-memory ETag validator cache for conditional GET (`If-None-Match` -> 304 Not Modified, 0 wire bytes).
// Strictly scoped by `readKey(path)` (includes viewingAs), cleared on sign-out and non-GET writes,
// and never stores unsettled (`reading: true` / `stale_since`) responses. Disk-cache `no-store` stays intact.
const ETAG_KEPT_MOST = 128;
const etagCache = new Map<string, CachedEtag>();
const SESSION_CACHE_PREFIX = "plx.fresh-session.v1 ";
const SESSION_ETAG_PREFIX = "plx.etag-session.v1 ";
export const SESSION_INSIGHTS_UNAVAILABLE_PREFIX = "plx.insights-not-served.v1 ";
const SESSION_CACHE_MAX_CHARS = 256_000;
let freshFetchRef: unknown = null;
function isFreshEntryValid(hit: { at: number; ttl: number; sseEpoch: number }): boolean {
  const effectiveTtl =
    isSseHealthy() && hit.sseEpoch === sseInvalidationEpoch()
      ? Math.max(hit.ttl, SSE_EXTENDED_FRESH_MS)
      : hit.ttl;
  return Date.now() - hit.at < effectiveTtl;
}
function isPaneEntryValid(hit: { at: number; sseEpoch: number }): boolean {
  const effectiveTtl =
    isSseHealthy() && hit.sseEpoch === sseInvalidationEpoch()
      ? Math.max(PANE_REUSE_MS, SSE_FRESH_MS)
      : PANE_REUSE_MS;
  return Date.now() - hit.at < effectiveTtl;
}
export function syncFreshFetch(): void {
  const cur = typeof fetch === "function" ? fetch : null;
  if (freshFetchRef !== cur) {
    freshReads.clear();
    paneKept.clear();
    etagCache.clear();
    batch.resetSupport();
    freshFetchRef = cur;
    for (const h of domainCacheHooks) h.onFetchChange?.();
  }
}
function clearSessionFresh(except?: { principal: string }, includeEtags = true): void {
  if (typeof window === "undefined") return;
  try {
    for (let i = window.sessionStorage.length - 1; i >= 0; i--) {
      const k = window.sessionStorage.key(i);
      const isFresh = !!k?.startsWith(SESSION_CACHE_PREFIX) || !!k?.startsWith(SESSION_INSIGHTS_UNAVAILABLE_PREFIX);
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
function readSessionEtag(path: string): CachedEtag | undefined {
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
export function readSessionFreshEntry<T>(path: string, ttlMs: number): { got: T; at: number } | undefined {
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
export function writeSessionFresh(path: string, got: unknown): void {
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
  paneKept.clear();
  freshReads.clear();
  etagCache.clear();
  batch.resetSupport();
  clearSessionFresh();
  for (const h of domainCacheHooks) h.onSessionReset?.();
});

onSseInvalidation(() => {
  bundleFresh = null;
  bundleKept = null;
  bundleGiven.clear();
  if (typeof window !== "undefined") {
    clearKeptBundles();
    delete (window as unknown as { __plxEarly?: unknown }).__plxEarly;
  }
  freshReads.clear();
  paneKept.clear();
  clearSessionFresh(undefined, false);
  for (const h of domainCacheHooks) h.onSseInvalidation?.();
});

export function peekFresh<T>(path: string): T | undefined {
  syncFreshFetch();
  const key = readKey(path);
  const hit = freshReads.get(key);
  if (!hit) return undefined;
  if (!isFreshEntryValid(hit)) {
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
  if (!isPaneEntryValid(hit)) {
    paneKept.delete(key);
    return undefined;
  }
  return hit.got as T;
}

registerFreshPeeker((path: string, opts?: { allowSessionStorage?: boolean }) => {
  syncFreshFetch();
  const key = readKey(path);
  const hit = freshReads.get(key);
  if (hit && isFreshEntryValid(hit)) {
    return { value: hit.got, at: hit.at, fresh: true };
  }
  const paneHit = paneKept.get(`pane ${key}`);
  if (paneHit && isPaneEntryValid(paneHit)) {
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

export function seedFresh(path: string, got: unknown, ttlMs: number, at = Date.now()): void {
  syncFreshFetch();
  if (!isSettledAnswer(got)) return;
  const key = readKey(path);
  freshReads.delete(key);
  freshReads.set(key, { at, ttl: ttlMs, got, sseEpoch: sseInvalidationEpoch() });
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

export function getSessionFresh<T>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const key = readKey(path);
  const request = requestKey(path);
  const hit = freshReads.get(key);
  if (hit && isFreshEntryValid(hit)) return Promise.resolve(hit.got as T);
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
    const before = readGeneration();
    const read = shared(`fresh ${request}`, (s) => getJson<T>(path, s, ahead), signal);
    read.then(
      (got) => {
        if (readGeneration() !== before || request !== requestKey(path)) return;
        seedFresh(path, got, ttlMs);
        writeSessionFresh(path, got);
      },
      () => undefined,
    );
    return read;
  };
  return run();
}

export function getSessionFreshRead<T extends { reading?: boolean | null }>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  if (!bundleMayAnswer(path)) {
    const key = readKey(path);
    const hit = freshReads.get(key);
    if (hit && isFreshEntryValid(hit)) return Promise.resolve(hit.got as T);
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
    const before = readGeneration();
    const read = getRead<T>(path, sharedSignal, ahead);
    read.then(
      (got) => {
        if (readGeneration() !== before || got?.reading) return;
        seedFresh(path, got, ttlMs);
        writeSessionFresh(path, got);
      },
      () => undefined,
    );
    return read;
  }, signal);
}

export function getFresh<T>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const key = readKey(path);
  const hit = freshReads.get(key);
  if (hit && isFreshEntryValid(hit)) return Promise.resolve(hit.got as T);
  const before = readGeneration();
  const read = shared(`fresh ${key}`, (s) => getJson<T>(path, s, ahead), signal);
  read.then(
    (got) => {
      if (readGeneration() !== before) return;
      seedFresh(path, got, ttlMs);
    },
    () => undefined,
  );
  return read;
}

export function getFreshRead<T extends { reading?: boolean | null }>(path: string, ttlMs: number, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  if (!bundleMayAnswer(path)) {
    const key = readKey(path);
    const hit = freshReads.get(key);
    if (hit && isFreshEntryValid(hit)) return Promise.resolve(hit.got as T);
  }
  const before = readGeneration();
  const read = getRead<T>(path, signal, ahead);
  read.then(
    (got) => {
      if (readGeneration() !== before || got?.reading) return;
      seedFresh(path, got, ttlMs);
    },
    () => undefined,
  );
  return read;
}

export function getPaneRead<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const key = `pane ${readKey(path)}`;
  const hit = paneKept.get(key);
  if (hit && isPaneEntryValid(hit)) return Promise.resolve(hit.got as T);
  const before = readGeneration();
  const read = shared(key, (s) => getJson<T>(path, s, ahead), signal);
  read.then(
    (got) => {
      if (readGeneration() !== before) return;   // read across a write: never kept
      // a stale or still-reading answer is asked for again soon: never reused
      if (!isSettledAnswer(got)) return;
      paneKept.delete(key);
      paneKept.set(key, { at: Date.now(), got, sseEpoch: sseInvalidationEpoch() });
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

function normalizeEarlyAnswer(got: EarlyAnswer): EarlyAnswer {
  if (!got.wire || got.body === undefined) return got;
  const decoded = decodeCompactWire(got.body);
  return { ...got, body: decoded, text: JSON.stringify(decoded), wire: false };
}

function noteEarlyAnswer(path: string, got: EarlyAnswer, began: string): EarlyAnswer {
  const norm = normalizeEarlyAnswer(got);
  if (norm.door || norm.session) {
    const h = new Headers();
    if (norm.door) h.set(DOOR_HEADER, norm.door);
    if (norm.session) h.set(SESSION_HEADER, norm.session);
    noteAnswerHeaders(h);
  }
  if (began !== readGeneration() || norm.body === undefined) return norm;
  const text = typeof norm.text === "string" ? norm.text : undefined;
  const door = typeof norm.door === "string" ? norm.door : null;
  if (text !== undefined) {
    rememberAnswer(path, text, door, norm.body);
    if (typeof norm.etag === "string" && norm.etag) {
      recordEtagEntry(path, norm.etag, text, norm.body, door);
    }
  }
  return norm;
}

function lookupCachedEtag(path: string): CachedEtag | undefined {
  if (!path.startsWith("/api/")) return undefined;
  const etagKey = readKey(path);
  let cached = etagCache.get(etagKey);
  if (!cached) {
    const fromSession = readSessionEtag(path);
    if (fromSession) {
      etagCache.set(etagKey, fromSession);
      cached = fromSession;
    }
  }
  return cached;
}

async function fetchJsonDirect<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  const etagKey = path.startsWith("/api/") ? readKey(path) : null;
  const cachedEtag = etagKey ? lookupCachedEtag(path) : undefined;
  let res: Response;
  const began = readGeneration();
  try {
    res = await call(path, { signal, ahead, ifNoneMatch: cachedEtag?.etag });
  } catch (e) {
    if (began === readGeneration() && e instanceof ApiError && e.status === 404) {
      if (etagKey) etagCache.delete(etagKey);
      forgetAnswer(path); // a kept answer for a record that is gone
    }
    throw e;
  }
  if (res.status === 304 && cachedEtag) {
    const freshDoor = res.headers.get(DOOR_HEADER) ?? cachedEtag.door;
    const freshEtag = res.headers.get("etag") ?? cachedEtag.etag;
    if (began === readGeneration()) {
      rememberAnswer(path, cachedEtag.text, freshDoor, cachedEtag.body);
      if (etagKey && freshEtag && freshEtag !== cachedEtag.etag) {
        recordEtagEntry(path, freshEtag, cachedEtag.text, cachedEtag.body, freshDoor);
      }
    }
    return cachedEtag.body as T;
  }
  const text = await res.text();
  const parsed = JSON.parse(text) as unknown;
  const isCompactWire = res.headers.get("x-plx-wire") === "1";
  const body = (isCompactWire ? decodeCompactWire<T>(parsed) : parsed) as T;
  const storedText = isCompactWire ? JSON.stringify(body) : text;
  const door = res.headers.get(DOOR_HEADER);
  if (began === readGeneration()) {
    rememberAnswer(path, storedText, door, body); // not an answer read before a change of yours
    const etag = res.headers.get("etag");
    if (etagKey && etag && isSettledAnswer(body)) {
      recordEtagEntry(path, etag, storedText, body, door);
    }
  }
  return body;
}

const batch = createBatchTransport({
  call, fetchJsonDirect, lookupCachedEtag, recordEtagEntry, readGeneration,
  discardEtag: (path) => { etagCache.delete(readKey(path)); },
});
export const setBatchTransportEnabled = batch.setBatchTransportEnabled;

async function fetchJson<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  syncFreshFetch();
  return batch.get<T>(path, signal, ahead);
}

export async function getJson<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  // the head script read it with the cookie alone (cookie mode, the reader's own view): its
  // answer stands in once; a refused or failed early read is read again through `call`
  if (!ahead && !tokenProvider && !viewingAs()) {
    const early = takeEarly(`r:${path}`, signal);
    if (early) {
      const began = readGeneration();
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
        const norm = noteEarlyAnswer(path, got, began);
        return norm.body as T;
      }
    }
  }
  // Single-flight deduplication for concurrent identical GETs across panels, tabs, and prefetches.
  // Typed autocomplete lookups (`/api/suggest`) keep their caller's direct AbortSignal.
  if (path.startsWith("/api/") && !path.startsWith("/api/suggest")) {
    return shared(`get ${requestKey(path)}`, (s) => fetchJson<T>(path, s, ahead), signal);
  }
  return fetchJson<T>(path, signal, ahead);
}

/** One GET of an API path, as the page's own read of it (the route table's loader: read-ahead, warm-up).
 * The answer is exactly what the path sends; `ahead` marks a read nobody is waiting on. */
export function readPath<T>(path: string, signal?: AbortSignal, ahead = false): Promise<T> {
  if (!ahead && (path === "/api/schedule/overview" || path.startsWith("/api/schedule/overview?"))) {
    return getSessionFresh<T>(path, 60_000, signal, false);
  }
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

export function shared<T>(key: string, run: (signal: AbortSignal) => Promise<T>, signal?: AbortSignal): Promise<T> {
  if (signal?.aborted) return Promise.reject(signal.reason ?? new DOMException("aborted", "AbortError"));
  key = `${readGeneration()} ${key}`;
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
export function readKey(path: string): string {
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
export function waitForPrincipal(signal?: AbortSignal): Promise<void> {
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
    principalEpoch += 1;
    const under = [...inflight.values()];
    inflight.clear();
    for (const e of under) e.ctl.abort();
    bundleFresh = null;
    bundleKept = null;
    bundleGiven.clear();
    freshReads.clear();
    paneKept.clear();
    etagCache.clear();
    for (const h of domainCacheHooks) h.onPrincipalChange?.();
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
      for (const h of domainCacheHooks) h.onPrincipalFirstSet?.();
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
  const began = readGeneration();
  const askedBy = bundlePrincipal;
  const askedAs = viewingAs()?.key ?? "";
  bundleFresh = getJson<{ parts?: Bundle }>("/api/home/bundle").then(
    (got) => {
      const parts = got?.parts && typeof got.parts === "object" ? got.parts : null;
      if (began !== readGeneration()) return null;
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
  wire?: boolean;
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
  const began = readGeneration();
  const early = await takeEarly("config", signal);
  if (early?.ok && early.body && typeof early.body === "object") {
    const norm = noteEarlyAnswer("/api/auth/config", early, began);
    return norm.body as AuthConfig;
  }
  return getJson<AuthConfig>("/api/auth/config", signal);
}

export async function getMe(signal?: AbortSignal): Promise<Me> {
  // the head script read it with the session cookie alone: the answer only while no
  // Microsoft token is sent (Entra mode reads it again with the token)
  const began = readGeneration();
  const early = tokenProvider ? (takeEarly("me"), null) : await takeEarly("me", signal);
  if (early?.ok && early.body && typeof early.body === "object") {
    const norm = noteEarlyAnswer("/api/me", early, began);
    return norm.body as Me;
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


/** Remove specific paths from all client caches (in-memory, sessionStorage, early reads). */
export function clearCachedPaths(paths: readonly string[]): void {
  dropCachedPaths(paths);
  noteOwnWrite("/api/autopilot/drafts");
  rereadActive();
}

function dropCachedPaths(paths: readonly string[]): void {
  const as = viewingAs()?.key ?? "";
  for (const p of paths) {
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
}

export const PREFETCH_MAX_INFLIGHT = 2;
export const prefetchActive = new Map<string, AbortController>();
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

export function warmSessionJson(path: string, ttlMs: number): void {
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
export function warmFreshJson(path: string, ttlMs: number): void {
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

export function warmPaneJson(path: string): void {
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
