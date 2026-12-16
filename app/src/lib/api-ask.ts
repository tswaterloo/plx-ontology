import { ApiError, apiErrorFrom } from "./errors";
import { SseParser } from "./sse";
import { isSseHealthy, SSE_FRESH_MS, sseInvalidationEpoch } from "./use-read";
import {
  call,
  getFresh,
  getJson,
  getSessionFresh,
  getWritesSent,
  headers,
  sendWithIdentity,
  isSsrHydratingInBrowser,
  PREFETCH_MAX_INFLIGHT,
  prefetchActive,
  readGeneration,
  invalidateChatList,
  requestKey,
  readSessionFreshEntry,
  registerApiCacheHooks,
  shared,
  viewAsHeader,
  writeSessionFresh,
} from "./api-core";
import type {
  AskActiveRun,
  AskChats,
  AskChatUpdate,
  AskEvent,
  AskObserved,
  AskOptionalityCatalog,
  AskOptionalityResolution,
  AskOptionalityResolveRequest,
  AskPersonAnswered,
  AskPersonReply,
  AskRequest,
  AskRunStop,
  GapList,
  MeasureCandidate,
  MeasureCandidateApprove,
  MeasureCandidateDismiss,
  MeasureCandidateList,
  MeasureCandidatePropose,
  MeasureCandidateStatus,
} from "./types";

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



const ASK_EVENTS = new Set(["understanding", "status", "sources", "verdict", "charts", "documents", "token", "ask_person", "answer", "error"]);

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

/** The server's header saying how long the run has been going (``ask_runs.RUN_ELAPSED_HEADER``). */
export const RUN_ELAPSED_HEADER = "X-PLX-Run-Elapsed-Ms";

/** The run's clock from a stream response: absent (an older server) or unreadable says so in
 * the console and yields nothing, so the turn keeps the start it has (never a reset to 0). */
function runClock(res: Response): AskEvent | null {
  const raw = res.headers?.get?.(RUN_ELAPSED_HEADER);
  const ms = raw == null ? NaN : Number(raw);
  if (!Number.isFinite(ms) || ms < 0) {
    console.warn(`Ask stream: ${RUN_ELAPSED_HEADER} ${raw == null ? "missing" : "unreadable"}; the timer keeps the start it has`);
    return null;
  }
  return { event: "run", data: { elapsed_ms: ms, received_ms: Date.now() } };
}

async function* readAskStream(res: Response): AsyncGenerator<AskEvent> {
  if (!res.body) throw new ApiError(res.status, "stream_interrupted");
  const clock = runClock(res);
  if (clock) yield clock;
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
export async function* ask(req: AskRequest, signal?: AbortSignal, opts: { machine?: boolean } = {}): AsyncGenerator<AskEvent> {
  viewAsHeader("/api/ask", "POST");
  if (!opts.machine) invalidateChatList();
  const body = JSON.stringify(req);
  // machine: a run for a part of the app (a document's Ask), kept off the person's chats list
  const res = await sendWithIdentity("/api/ask", (h) => ({ method: "POST", credentials: "same-origin", headers: h, body, signal }),
    { "Content-Type": "application/json", Accept: "text/event-stream", ...(opts.machine ? { "X-PLX-Machine-Ask": "1" } : {}) });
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
  const res = await sendWithIdentity(path, (h) => ({ method: "GET", credentials: "same-origin", headers: h, signal }),
    { Accept: "text/event-stream", ...as });
  if (!res.ok) throw await apiErrorFrom(res);
  yield* readAskStream(res);
}

/**
 * POST /api/ask/runs/{conversation_id}/stop: explicitly cancel an in-flight Ask run.
 */
export async function stopAskRun(conversationId: string, clientRun?: string): Promise<AskRunStop> {
  const path = `/api/ask/runs/${encodeURIComponent(conversationId)}/stop${clientRun ? `?client_run=${encodeURIComponent(clientRun)}` : ""}`;
  viewAsHeader(path, "POST");
  const res = await sendWithIdentity(path, (h) => ({ method: "POST", credentials: "same-origin", headers: h }), { Accept: "application/json" });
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


// Hot-tier cache for the unfiltered Ask chats list (per session and view-as, dropped on sign-out,
// door change, refused session, any write, or a new Ask question): 2nd-visit Ask paints the rail
// at once and revalidates quietly in the background without blocking `ready`.
const askChatsKept = new Map<string, AskChats>();
const askChatsRefreshing = new Set<string>();
const askChatsPrefetchedAt = new Map<string, { at: number; writes: number }>();
const askChatsFetchedAt = new Map<string, { at: number; writes: number; sseEpoch: number }>();
let askHooksRegistered = false;
function ensureAskHooks(): void {
  if (askHooksRegistered) return;
  askHooksRegistered = true;
  const clearChats = () => {
    askChatsKept.clear();
    askChatsPrefetchedAt.clear();
    askChatsFetchedAt.clear();
  };
  registerApiCacheHooks({
    onWrite: clearChats,
    onAskWrite: clearChats,
    onPrincipalChange: clearChats,
    onSseInvalidation: clearChats,
    onSessionReset: () => {
      clearChats();
      askChatsRefreshing.clear();
      resetWarmAsk();
    },
  });
}

/** Quietly warm unfiltered Ask chats on hover/focus intent without disturbing active reads. */
export function prefetchAskChats(): Promise<void> {
  ensureAskHooks();
  const key = requestKey("/api/ask/chats");
  const pref = askChatsPrefetchedAt.get(key);
  if (askChatsKept.has(key) && pref && pref.writes === getWritesSent() && Date.now() - pref.at < 30_000) {
    return Promise.resolve();
  }
  const stored = readSessionFreshEntry<AskChats>("/api/ask/chats", 60_000);
  if (stored) {
    askChatsKept.set(key, stored.got);
    askChatsPrefetchedAt.set(key, { at: stored.at, writes: getWritesSent() });
    return Promise.resolve();
  }
  const slotKey = requestKey("/api/ask/chats");
  if (prefetchActive.has(slotKey) || prefetchActive.size >= PREFETCH_MAX_INFLIGHT) {
    return Promise.resolve();
  }
  const ctl = new AbortController();
  prefetchActive.set(slotKey, ctl);
  const before = getWritesSent();
  const began = readGeneration();
  return shared(`chats ${key}`, (s) => getJson<AskChats>("/api/ask/chats", s, true), ctl.signal)
    .then((got) => {
      if (began === readGeneration() && key === requestKey("/api/ask/chats")) {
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
  ensureAskHooks();
  const key = requestKey("/api/ask/chats");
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
  ensureAskHooks();
  const trimmed = q?.trim() ?? "";
  if (trimmed) {
    return getJson<AskChats>(`/api/ask/chats?q=${encodeURIComponent(trimmed)}`, signal);
  }
  const key = requestKey("/api/ask/chats");
  const hit = askChatsKept.get(key);
  if (hit) {
    const pref = askChatsPrefetchedAt.get(key);
    if (pref && pref.writes === getWritesSent() && Date.now() - pref.at < 30_000) {
      // Freshly prefetched moments ago: serve cleanly across all mounted consumers until TTL/write
      return hit;
    }
    const fetched = askChatsFetchedAt.get(key);
    if (
      isSseHealthy() &&
      fetched &&
      fetched.writes === getWritesSent() &&
      fetched.sseEpoch === sseInvalidationEpoch() &&
      Date.now() - fetched.at < SSE_FRESH_MS
    ) {
      return hit;
    }
    if (!askChatsRefreshing.has(key)) {
      askChatsRefreshing.add(key);
      const before = getWritesSent();
      const began = readGeneration();
      void getJson<AskChats>("/api/ask/chats", undefined, true)
        .then(
          (fresh) => {
            if (began === readGeneration() && key === requestKey("/api/ask/chats")) {
              askChatsKept.set(key, fresh);
              askChatsFetchedAt.set(key, { at: Date.now(), writes: before, sseEpoch: sseInvalidationEpoch() });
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
    askChatsFetchedAt.set(key, { at: stored.at, writes: getWritesSent(), sseEpoch: sseInvalidationEpoch() });
    return stored.got;
  }
  const before = getWritesSent();
  const began = readGeneration();
  const got = await shared(`chats ${key}`, (s) => getJson<AskChats>("/api/ask/chats", s), signal);
  if (began === readGeneration() && key === requestKey("/api/ask/chats")) {
    askChatsKept.set(key, got);
    askChatsFetchedAt.set(key, { at: Date.now(), writes: before, sseEpoch: sseInvalidationEpoch() });
    writeSessionFresh("/api/ask/chats", got);
  }
  return got;
}

/** Start a warm Ask session when the person opens or focuses the Ask box (throttled per tab). */
const WARM_ASK_COOLDOWN_MS = 120_000;
let lastWarmAskAt = 0;
let warmAskRefused = false;

export function resetWarmAsk(): void {
  lastWarmAskAt = 0;
  warmAskRefused = false;
}

export function warmAsk(): void {
  ensureAskHooks();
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
  ensureAskHooks();
  const pending = call(`/api/ask/chats/${encodeURIComponent(conversationId)}`, { method: "POST", json: body });
  // call invalidates synchronously before sending. Also retire reads made while
  // the write was outstanding, unless another mutation or event superseded it.
  const key = requestKey("/api/ask/chats");
  const began = readGeneration();
  const got = (await (await pending).json()) as AskChats;
  if (began === readGeneration() && key === requestKey("/api/ask/chats")) {
    invalidateChatList();
    askChatsKept.set(requestKey("/api/ask/chats"), got);
    writeSessionFresh("/api/ask/chats", got);
  }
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
