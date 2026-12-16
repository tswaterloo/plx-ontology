"use client";

import { useCallback, useSyncExternalStore } from "react";
import type { Turn } from "@/components/answer-card";
import * as apiClient from "./api";
import { stripPortedContextPrefix } from "./ask-port";
import type { Attachment } from "./attachments";
import { ApiError, noticeKind, plainError } from "./errors";
import { onSessionReset } from "./session-cache";
import type { Answer, AskActiveRun, AskEvent, AskInterruptedRun, AskRequest, AskTurnEnded, HistoryTurn } from "./types";

/** Maximum inactive (non-current, non-streaming, non-queued) threads retained in memory. */
export const MAX_INACTIVE_THREADS = 20;

const ACTIVE_STORAGE_KEY = "plx.ask.active";
const REATTACH_ATTEMPTS = 2;
const REATTACH_DELAY_MS = 1200;

export const RUN_INTERRUPTED_ERROR = "This answer was interrupted when the Workbench restarted. Please ask again.";

function isStream404Error(err: unknown): boolean {
  if (err instanceof ApiError) return err.status === 404;
  return Boolean(err && typeof err === "object" && "status" in err && (err as { status?: unknown }).status === 404);
}

function optionalApi<K extends keyof typeof apiClient>(name: K): (typeof apiClient)[K] | undefined {
  try {
    const fn = apiClient[name];
    return typeof fn === "function" ? fn : undefined;
  } catch {
    return undefined;
  }
}

/** What a run the person stopped says: a plain notice, never an error (12-09 walk). */
export const STOPPED_ERROR = "Stopped.";

/** A reopened question whose run an update of the Workbench is still finishing in its previous process. */
export const RUN_STILL_FINISHING = "This answer is still being finished after a Workbench update. Open this chat again in a minute to see it.";

/** A kept turn that ended before its answer (stopped, cut by a restart, gone quiet, failed) as
 * it read when it ended: the question kept, how it ended, the steps and files it had by then,
 * and Ask it again (12-15: a chat stopped before its first answer could not be reopened). */
export function endedTurn(question: string, ended: AskTurnEnded): Omit<Turn, "id"> {
  const steps = ended.steps && ended.steps.length > 0 ? { steps: [...ended.steps] } : {};
  const files = ended.documents && ended.documents.length > 0 ? { liveDocuments: ended.documents } : {};
  switch (ended.reason) {
    case "stopped":
      return { question, phase: "error", streamed: "", error: STOPPED_ERROR, stopped: true, ...steps, ...files };
    case "restart":
      return { question, phase: "error", streamed: "", error: RUN_INTERRUPTED_ERROR, retryLabel: "Resend", ...steps, ...files };
    default:
      return { question, phase: "error", streamed: "", error: ended.message || "This answer didn't finish. Ask it again.", ...steps, ...files };
  }
}

/** Pure: every step of the run once, in the order the work did them (none dropped: the list
 * shows the earlier ones folded, 12-15). A step numbered by the run (``ordinal``, from 1) goes
 * in its place, so the steps a reattach is sent again land on themselves instead of being
 * added twice; an unnumbered one is added unless it repeats the last. */
export function placeStep(steps: readonly string[], said: string, ordinal?: number | null): string[] {
  const list = steps as string[];
  if (!said) return list;
  if (typeof ordinal === "number" && Number.isInteger(ordinal) && ordinal >= 1) {
    if (ordinal <= list.length) {
      if (list[ordinal - 1] === said) return list;
      // the run says a different step at this number: the run's list is the truth
      return [...list.slice(0, ordinal - 1), said];
    }
    if (list[list.length - 1] === said) return list;
    return [...list, said];
  }
  return list[list.length - 1] !== said ? [...list, said] : list;
}

/** Pure: when the run started, by this browser's clock. The earliest start known is kept (a
 * reconnect, reload or re-render never moves it later, so the timer never goes back); the
 * server's word is the run's own clock less the time its response took to arrive. */
export function runStart(known: number | undefined, clock: { elapsed_ms: number; received_ms: number }): number | undefined {
  if (!Number.isFinite(clock?.elapsed_ms) || !Number.isFinite(clock?.received_ms)) return known;
  const start = clock.received_ms - Math.max(0, clock.elapsed_ms);
  return known === undefined ? start : Math.min(known, start);
}

/** Pure: fold one stream event into a turn. */
export function applyEvent(turn: Turn, ev: AskEvent): Turn {
  switch (ev.event) {
    case "understanding":
      return { ...turn, understanding: ev.data };
    case "run":
      return { ...turn, startedMs: runStart(turn.startedMs, ev.data) };
    case "status": {
      const said = typeof ev.data?.message === "string" ? ev.data.message : "";
      // a read after words streamed: those words were the work's own narration, and the
      // work is reading again (not writing) until the next words come
      const reading = turn.phase === "streaming" && (ev.data?.step === "reading" || ev.data?.step === "searching");
      return { ...turn, phase: reading ? "thinking" : turn.phase, status: said || turn.status, steps: placeStep(turn.steps ?? [], said, ev.data?.ordinal) };
    }
    case "verdict":
      return typeof ev.data?.text === "string" && ev.data.text.trim() ? { ...turn, verdict: ev.data.text.trim() } : turn;
    case "charts": {
      const incoming = Array.isArray(ev.data?.charts) ? ev.data.charts : [];
      return incoming.length > 0 ? { ...turn, charts: incoming, simple: true } : turn;
    }
    case "documents": {
      // the files kept so far, the latest version of each (the answer's own list when it ends)
      const kept = Array.isArray(ev.data?.documents) ? ev.data.documents : [];
      return kept.length > 0 ? { ...turn, liveDocuments: kept } : turn;
    }
    case "sources":
      return { ...turn, sourcesFound: Array.isArray(ev.data.sources) ? ev.data.sources.length : turn.sourcesFound };
    case "token": {
      const text = typeof ev.data?.text === "string" ? ev.data.text : "";
      // whole: the answer so far in full, as the server's gate passed it (replaces what was shown)
      return { ...turn, phase: "streaming", streamed: ev.data?.whole ? text : turn.streamed + text, simple: turn.simple || !!ev.data?.whole };
    }
    case "ask_person": {
      // a question the run waits on, then the same question answered: one entry per id
      const q = ev.data;
      if (!q || typeof q.question_id !== "string") return turn;
      const asks = turn.asks ?? [];
      const known = asks.some((a) => a.question_id === q.question_id);
      return { ...turn, asks: known ? asks.map((a) => (a.question_id === q.question_id ? q : a)) : [...asks, q] };
    }
    case "answer":
      return { ...turn, phase: "done", answer: ev.data, status: undefined };
    case "error":
      return { ...turn, phase: "error", error: plainError(ev.data), notice: noticeKind(ev.data) };
    default:
      return turn;
  }
}

/** What the Ask URL asks for, as one key: the same question with another scope, source, meeting, item or page is another request. */
export function askUrlKey(p: { q: string | null; object: string | null; source?: string; meeting: string | null; item: string | null; page: string | null; brief?: string | null }): string {
  return [p.q, p.object, p.source, p.meeting, p.item, p.page, p.brief ?? ""].join("\u0000");
}

/** Optional domain space hint attached when asking inside a Genie Space. */
export interface RunSpaceOptions {
  /** Page context (a meeting, a panel): sent as `ported`, data beside the question. */
  promptPrefix?: string;
  /** The department focus picked: sent as `focus`, an instruction (never fenced as data). */
  focus?: string;
  spaceLabel?: string;
  displayQuestion?: string;
}

/** The request a turn was sent with, kept whole so Retry sends exactly it again. */
export type AskRunExtra = Pick<
  AskRequest,
  "context" | "mode" | "display_format" | "skill" | "sources" | "instruction" | "clarified" | "deep" | "focus"
>;

export interface TurnRequest {
  objectId?: string;
  source?: string;
  files: Attachment[];
  extra: AskRunExtra;
  promptPrefix?: string;
  spaceLabel?: string;
}

/** A follow-up waiting in the conversation stream while an earlier turn finishes. */
export interface QueuedFollowUp {
  id: string;
  question: string;
  objectId?: string;
  source?: string;
  files: Attachment[];
  extra: AskRunExtra;
  queuedAt: string;
  promptPrefix?: string;
  spaceLabel?: string;
}

/** Every prior turn, whole, sent as context so follow-ups ("and the other one?") resolve. */
export function historyOf(turns: Turn[]): HistoryTurn[] {
  const out: HistoryTurn[] = [];
  for (const t of turns) {
    out.push({ role: "user", text: t.question });
    if (t.phase === "done" && t.answer) out.push({ role: "assistant", text: t.answer.direct_answer });
  }
  return out;
}

/** The conversation id the server gave the last finished answer, if any. */
export function conversationOf(turns: Turn[]): string | undefined {
  for (let i = turns.length - 1; i >= 0; i--) {
    const id = turns[i].answer?.conversation_id;
    if (id && /^[A-Za-z0-9_-]{1,80}$/.test(id)) return id;
  }
  return undefined;
}

function newId(): string {
  return typeof crypto !== "undefined" && "randomUUID" in crypto
    ? crypto.randomUUID()
    : `${Date.now().toString(36)}-${Math.random().toString(36).slice(2)}`;
}

function newConversationId(): string {
  if (typeof crypto !== "undefined" && "getRandomValues" in crypto) {
    const bytes = new Uint8Array(8);
    crypto.getRandomValues(bytes);
    return Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return `${Date.now().toString(16)}${Math.random().toString(16).slice(2, 10)}`.slice(0, 16);
}

function isTurnBusy(turn: Turn | undefined): boolean {
  return !!turn && (turn.phase === "thinking" || turn.phase === "streaming");
}

function saveActiveAskId(id: string | null): void {
  if (typeof window === "undefined") return;
  try {
    if (id) window.sessionStorage.setItem(ACTIVE_STORAGE_KEY, id);
    else window.sessionStorage.removeItem(ACTIVE_STORAGE_KEY);
  } catch {
    // private browsing / storage unavailable
  }
}

/** The conversation id that was active on /ask before a full browser reload, if any. */
export function lastActiveAskId(): string | null {
  if (typeof window === "undefined") return null;
  try {
    const id = window.sessionStorage.getItem(ACTIVE_STORAGE_KEY);
    return id && /^[A-Za-z0-9_-]{1,80}$/.test(id) ? id : null;
  } catch {
    return null;
  }
}

export interface RunningChatInfo {
  conversation_id: string;
  title: string;
  started_at: string;
}

interface ThreadRecord {
  conversationId: string;
  title: string;
  startedAt: string;
  turns: Turn[];
  queue: QueuedFollowUp[];
  ctrl: AbortController | null;
  runSeq: number;
  /** the app's id of the ask under way (`client_run`): its Stop stops it even when sent
   * before the ask reached the API */
  clientRun?: string;
}

interface ScopeSnapshot {
  currentId: string | null;
  turns: Turn[];
  queued: readonly QueuedFollowUp[];
  busy: boolean;
  anyRunning: boolean;
  runningIds: ReadonlySet<string>;
  runningChats: readonly RunningChatInfo[];
}

const EMPTY_TURNS: Turn[] = [];
const EMPTY_QUEUE: readonly QueuedFollowUp[] = [];
const EMPTY_SET: ReadonlySet<string> = new Set();
const EMPTY_CHATS: readonly RunningChatInfo[] = [];

class ThreadStore {
  readonly scope: string;
  private currentId: string | null = null;
  private threads = new Map<string, ThreadRecord>();
  private listeners = new Set<() => void>();
  private startedUrlKey: string | null = null;
  private snapshot: ScopeSnapshot = {
    currentId: null,
    turns: EMPTY_TURNS,
    queued: EMPTY_QUEUE,
    busy: false,
    anyRunning: false,
    runningIds: EMPTY_SET,
    runningChats: EMPTY_CHATS,
  };

  constructor(scope: string) {
    this.scope = scope;
  }

  subscribe = (listener: () => void): (() => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  getSnapshot = (): ScopeSnapshot => this.snapshot;

  private emit(): void {
    const current = this.currentId ? this.threads.get(this.currentId) : undefined;
    const turns = current ? current.turns : EMPTY_TURNS;
    const queued = current && current.queue.length > 0 ? current.queue : EMPTY_QUEUE;
    const busy = isTurnBusy(turns[turns.length - 1]);
    const runningIds = new Set<string>();
    const runningChats: RunningChatInfo[] = [];
    for (const rec of this.threads.values()) {
      if (isTurnBusy(rec.turns[rec.turns.length - 1])) {
        runningIds.add(rec.conversationId);
        runningChats.push({
          conversation_id: rec.conversationId,
          title: rec.title,
          started_at: rec.startedAt,
        });
      }
    }
    this.snapshot = {
      currentId: this.currentId,
      turns,
      queued,
      busy,
      anyRunning: runningIds.size > 0,
      runningIds: runningIds.size > 0 ? runningIds : EMPTY_SET,
      runningChats: runningChats.length > 0 ? runningChats : EMPTY_CHATS,
    };
    for (const fn of [...this.listeners]) fn();
  }

  private rememberCurrent(): void {
    if (this.scope === "ask") saveActiveAskId(this.currentId);
  }

  /** Move `cid` to the most-recently-used tail of the Map and evict oldest inactive threads above MAX_INACTIVE_THREADS. */
  private touchThread(cid: string): void {
    const rec = this.threads.get(cid);
    if (!rec) return;
    this.threads.delete(cid);
    this.threads.set(cid, rec);
    this.evictInactiveThreads();
  }

  private evictInactiveThreads(): void {
    let inactiveCount = 0;
    for (const [cid, rec] of this.threads) {
      if (cid !== this.currentId && !isTurnBusy(rec.turns[rec.turns.length - 1]) && rec.queue.length === 0) {
        inactiveCount += 1;
      }
    }
    if (inactiveCount <= MAX_INACTIVE_THREADS) return;
    for (const [cid, rec] of [...this.threads.entries()]) {
      if (inactiveCount <= MAX_INACTIVE_THREADS) break;
      if (cid === this.currentId) continue;
      if (isTurnBusy(rec.turns[rec.turns.length - 1]) || rec.queue.length > 0) continue;
      this.threads.delete(cid);
      inactiveCount -= 1;
    }
  }

  hasThread(conversationId: string): boolean {
    return this.threads.has(conversationId);
  }

  isRunning(conversationId: string): boolean {
    const rec = this.threads.get(conversationId);
    return !!rec && isTurnBusy(rec.turns[rec.turns.length - 1]);
  }

  claimUrlKey(key: string): boolean {
    if (this.startedUrlKey === key) return false;
    this.startedUrlKey = key;
    return true;
  }

  clearUrlKey(): void {
    this.startedUrlKey = null;
  }

  select(conversationId: string): boolean {
    const rec = this.threads.get(conversationId);
    if (!rec || rec.turns.length === 0) return false;
    const changed = this.currentId !== conversationId;
    this.currentId = conversationId;
    this.touchThread(conversationId);
    if (changed) {
      this.rememberCurrent();
      this.emit();
    }
    return true;
  }

  /** Switch to a fresh empty chat view without aborting any background running chats. */
  reset(): void {
    this.startedUrlKey = null;
    if (this.currentId !== null) {
      this.currentId = null;
      this.rememberCurrent();
      this.evictInactiveThreads();
      this.emit();
    }
  }

  /** Explicitly cancel the active run in the currently viewed chat (Stop button only). */
  stop(): void {
    if (!this.currentId) return;
    const rec = this.threads.get(this.currentId);
    if (!rec) return;
    const cid = rec.conversationId;
    const ctrl = rec.ctrl;
    rec.ctrl = null;
    rec.runSeq += 1;
    ctrl?.abort();
    const last = rec.turns[rec.turns.length - 1];
    if (last && isTurnBusy(last)) {
      rec.turns = rec.turns.map((t) =>
        t.id === last.id ? { ...t, phase: "error", error: STOPPED_ERROR, stopped: true } : t,
      );
      this.emit();
    }
    const stopRun = optionalApi("stopAskRun");
    if (stopRun) {
      void stopRun(cid, rec.clientRun).catch(() => undefined);
    }
  }

  /** Abort all runs and wipe store (sign-out / session switch / test teardown). */
  clearAll(): void {
    for (const rec of this.threads.values()) {
      rec.ctrl?.abort();
    }
    this.threads.clear();
    this.currentId = null;
    this.startedUrlKey = null;
    this.rememberCurrent();
    this.emit();
  }

  private updateTurn(conversationId: string, turnId: string, fn: (t: Turn) => Turn): void {
    const rec = this.threads.get(conversationId);
    if (!rec) return;
    let nextCid = conversationId;
    rec.turns = rec.turns.map((t) => {
      if (t.id !== turnId) return t;
      const updated = fn(t);
      const serverCid = updated.answer?.conversation_id;
      if (serverCid && /^[A-Za-z0-9_-]{1,80}$/.test(serverCid) && serverCid !== conversationId) {
        nextCid = serverCid;
      }
      return updated;
    });
    if (nextCid !== conversationId) {
      this.threads.delete(conversationId);
      rec.conversationId = nextCid;
      this.threads.set(nextCid, rec);
      if (this.currentId === conversationId) {
        this.currentId = nextCid;
        this.rememberCurrent();
      }
    }
    this.emit();
  }

  private async consume(
    conversationId: string,
    turnId: string,
    seq: number,
    c: AbortController,
    streamFactory: (signal: AbortSignal) => AsyncGenerator<AskEvent>,
    allowReattach: boolean,
  ): Promise<void> {
    let cid = conversationId;
    const isCurrent = () => {
      const rec = this.threads.get(cid);
      return !!rec && rec.runSeq === seq;
    };
    const isDone = () => {
      const rec = this.threads.get(cid);
      const turn = rec?.turns.find((t) => t.id === turnId);
      return !turn || turn.phase === "done";
    };

    const drain = async (gen: AsyncGenerator<AskEvent>): Promise<"done" | "interrupted" | "error"> => {
      for await (const ev of gen) {
        if (!isCurrent()) return "done";
        if (ev.event === "error" && ev.data?.code === "stream_interrupted") {
          return "interrupted";
        }
        if (ev.event === "answer" && ev.data?.conversation_id && /^[A-Za-z0-9_-]{1,80}$/.test(ev.data.conversation_id)) {
          const prevCid = cid;
          cid = ev.data.conversation_id;
          this.updateTurn(prevCid, turnId, (t) => applyEvent(t, ev));
          return "done";
        }
        this.updateTurn(cid, turnId, (t) => applyEvent(t, ev));
        if (ev.event === "error") return "error";
      }
      return isDone() ? "done" : "interrupted";
    };

    let outcome: "done" | "interrupted" | "error" = "interrupted";
    let caught: unknown = null;
    try {
      outcome = await drain(streamFactory(c.signal));
    } catch (e) {
      caught = e;
      outcome = c.signal.aborted ? "error" : "interrupted";
    }

    // Transient drop while server run may still be alive: try reattaching to the server run,
    // then check work_log in case the run finished while disconnected (or right before a restart).
    const attachFn = allowReattach ? optionalApi("attachAskRun") : undefined;
    let streamMissing404 = allowReattach && isStream404Error(caught);
    if (outcome === "interrupted" && !c.signal.aborted && isCurrent() && attachFn) {
      if (!streamMissing404) {
        for (let attempt = 0; attempt < REATTACH_ATTEMPTS && !c.signal.aborted && isCurrent(); attempt++) {
          await new Promise<void>((resolve) => {
            const t = setTimeout(resolve, REATTACH_DELAY_MS);
            c.signal.addEventListener("abort", () => { clearTimeout(t); resolve(); }, { once: true });
          });
          if (c.signal.aborted || !isCurrent()) break;
          try {
            outcome = await drain(attachFn(cid, c.signal));
            caught = null;
            streamMissing404 = false;
            if (outcome !== "interrupted") break;
          } catch (e) {
            caught = e;
            if (isStream404Error(e)) {
              streamMissing404 = true;
              break;
            }
          }
        }
      }
      const getThreadFn = optionalApi("getWorkThread");
      if (outcome === "interrupted" && !c.signal.aborted && isCurrent() && getThreadFn) {
        try {
          const wt = await getThreadFn(`ask:${cid}`, c.signal, true);
          if (c.signal.aborted || !isCurrent()) return;
          const turns = wt.resume?.turns ?? [];
          const rec = this.threads.get(cid);
          const turn = rec?.turns.find((t) => t.id === turnId);
          const matched = turns.length > 0 ? turns[turns.length - 1] : null;
          const wireQuestion = turn?.request?.promptPrefix ? `${turn.request.promptPrefix}\n${turn.question}` : turn?.question;
          const matchedClean = matched?.question ? stripPortedContextPrefix(matched.question).cleanQuestion : undefined;
          const turnQ = turn?.question.trim();
          const wireQ = wireQuestion?.trim();
          const matchedQ = matched?.question?.trim();
          const matchedCleanQ = matchedClean?.trim();
          const matchedAnswerId = matched?.answer?.answer_id;
          const alreadyOwned = Boolean(
            matchedAnswerId &&
              rec?.turns.some((t) => t.id !== turnId && t.answer?.answer_id && t.answer.answer_id === matchedAnswerId),
          );
          if (
            turn &&
            matched?.answer &&
            !alreadyOwned &&
            (matchedQ === turnQ || matchedQ === wireQ || matchedCleanQ === turnQ)
          ) {
            this.updateTurn(cid, turnId, (t) => applyEvent(t, { event: "answer", data: matched.answer as unknown as Answer }));
            outcome = "done";
            caught = null;
            streamMissing404 = false;
          }
        } catch {
          // fall through to show the interrupted / original error
        }
      }
    }

    if (!isCurrent()) return;
    if (outcome !== "done") {
      if (c.signal.aborted) {
        this.updateTurn(cid, turnId, (t) =>
          t.phase === "done" ? t : { ...t, phase: "error", error: STOPPED_ERROR, stopped: true },
        );
      } else if (streamMissing404) {
        this.updateTurn(cid, turnId, (t) =>
          t.phase === "done"
            ? t
            : { ...t, phase: "error", error: RUN_INTERRUPTED_ERROR, notice: undefined, retryLabel: "Resend" },
        );
      } else if (caught !== null) {
        this.updateTurn(cid, turnId, (t) =>
          t.phase === "done" ? t : { ...t, phase: "error", error: plainError(caught), notice: noticeKind(caught) },
        );
      } else if (outcome === "interrupted") {
        this.updateTurn(cid, turnId, (t) =>
          t.phase === "done" ? t : applyEvent(t, { event: "error", data: { code: "stream_interrupted", message: "" } }),
        );
      }
    }
    const rec = this.threads.get(cid);
    if (rec && rec.runSeq === seq) {
      rec.ctrl = null;
      // Automatically dispatch the next queued follow-up the moment the active turn finishes.
      if (!c.signal.aborted && rec.queue.length > 0) {
        const [next, ...rest] = rec.queue;
        rec.queue = rest;
        this.emit();
        void this.runInThread(
          cid,
          next.question,
          next.objectId,
          next.source,
          next.files,
          next.extra,
          { promptPrefix: next.promptPrefix, spaceLabel: next.spaceLabel },
        );
        return;
      }
      this.evictInactiveThreads();
      this.emit();
    }
  }

  private async runInThread(
    cid: string,
    question: string,
    objectId?: string,
    source?: string,
    files: Attachment[] = [],
    extra: AskRunExtra = {},
    spaceOpts?: RunSpaceOptions,
  ): Promise<void> {
    const rec = this.threads.get(cid);
    if (!rec) return;
    const prior = rec.turns;
    rec.ctrl?.abort();
    const c = new AbortController();
    rec.ctrl = c;
    rec.runSeq += 1;
    const seq = rec.runSeq;
    const id = newId();
    // the focus is the person's direction: it rides in the request (kept for retry and follow-ups)
    if (spaceOpts?.focus?.trim()) extra = { ...extra, focus: spaceOpts.focus.trim().slice(0, 400) };

    // API-009: continuing an instruction sends its first turn's files again (the server
    // keeps none of them); after a reload the server asks for them by name instead
    const from = extra.instruction?.instruction_id;
    if (from && !files.length) files = prior.find((t) => t.answer?.answer_id === from)?.request?.files ?? [];
    const promptPrefix = spaceOpts?.promptPrefix?.trim() || undefined;
    const spaceLabel = spaceOpts?.spaceLabel?.trim() || undefined;
    const parsedShown = stripPortedContextPrefix(spaceOpts?.displayQuestion?.trim() || question);
    const shownQuestion = parsedShown.cleanQuestion || question;
    const effectiveSpaceLabel = spaceLabel || parsedShown.portedBadge;
    const request: TurnRequest = {
      ...(objectId ? { objectId } : {}),
      ...(source ? { source } : {}),
      files,
      extra,
      ...(promptPrefix ? { promptPrefix } : {}),
      ...(effectiveSpaceLabel ? { spaceLabel: effectiveSpaceLabel } : {}),
    };
    const turn: Turn = {
      id,
      question: shownQuestion,
      phase: "thinking",
      streamed: "",
      // the timer's start until the server's word (the stream's run clock) arrives
      startedMs: Date.now(),
      request,
      ...(effectiveSpaceLabel ? { spaceLabel: effectiveSpaceLabel } : {}),
    };
    rec.turns = [...prior, turn];
    rec.startedAt = new Date().toISOString();
    this.emit();

    const conversation_id = conversationOf(prior) ?? cid;
    const clientRun = `run-${newConversationId()}`;
    const live = this.threads.get(cid);
    if (live) live.clientRun = clientRun;
    // the page's context goes as data beside the question (`ported`), never in its words: the
    // saved question, the chat's title and the progress line stay the person's own
    await this.consume(
      cid,
      id,
      seq,
      c,
      (signal) =>
        apiClient.ask(
          {
            question,
            ...(promptPrefix ? { ported: promptPrefix.slice(0, 8000) } : {}),
            history: historyOf(prior),
            conversation_id,
            client_run: clientRun,
            ...(objectId ? { object_id: objectId } : {}),
            ...(source ? { source: source.slice(0, 4096) } : {}),
            ...(files.length ? { attachments: files.map((f) => ({ name: f.name, upload: f.upload })) } : {}),
            ...extra,
          },
          signal,
        ),
      this.scope === "ask",
    );
  }

  async run(
    question: string,
    objectId?: string,
    source?: string,
    files: Attachment[] = [],
    extra: AskRunExtra = {},
    spaceOpts?: RunSpaceOptions,
  ): Promise<void> {
    let rec = this.currentId ? this.threads.get(this.currentId) : undefined;
    if (!rec) {
      const cid = newConversationId();
      const cleanTitle = stripPortedContextPrefix(spaceOpts?.displayQuestion ?? question).cleanQuestion;
      rec = {
        conversationId: cid,
        title: cleanTitle.trim().slice(0, 120) || "Untitled",
        startedAt: new Date().toISOString(),
        turns: [],
        queue: [],
        ctrl: null,
        runSeq: 0,
      };
      this.threads.set(cid, rec);
      this.currentId = cid;
      this.touchThread(cid);
      this.rememberCurrent();
    } else {
      this.touchThread(rec.conversationId);
    }
    await this.runInThread(rec.conversationId, question, objectId, source, files, extra, spaceOpts);
  }

  /** Queue a follow-up right inside the active conversation stream; runs immediately if idle. */
  queueFollowUp(
    question: string,
    objectId?: string,
    source?: string,
    files: Attachment[] = [],
    extra: AskRunExtra = {},
    spaceOpts?: RunSpaceOptions,
  ): void {
    const rec = this.currentId ? this.threads.get(this.currentId) : undefined;
    if (!rec || !isTurnBusy(rec.turns[rec.turns.length - 1])) {
      void this.run(question, objectId, source, files, extra, spaceOpts);
      return;
    }
    const item: QueuedFollowUp = {
      id: newId(),
      question,
      ...(objectId ? { objectId } : {}),
      ...(source ? { source } : {}),
      files,
      extra,
      queuedAt: new Date().toISOString(),
      ...(spaceOpts?.promptPrefix ? { promptPrefix: spaceOpts.promptPrefix } : {}),
      ...(spaceOpts?.spaceLabel ? { spaceLabel: spaceOpts.spaceLabel } : {}),
    };
    rec.queue = [...rec.queue, item];
    this.emit();
  }

  /** Remove one queued follow-up before it runs. */
  removeQueued(queueId: string): void {
    const rec = this.currentId ? this.threads.get(this.currentId) : undefined;
    if (!rec) return;
    const next = rec.queue.filter((item) => item.id !== queueId);
    if (next.length !== rec.queue.length) {
      rec.queue = next;
      this.evictInactiveThreads();
      this.emit();
    }
  }

  /** Stop the active run cleanly and submit a steering follow-up immediately. */
  async steer(
    question: string,
    objectId?: string,
    source?: string,
    files: Attachment[] = [],
    extra: AskRunExtra = {},
    spaceOpts?: RunSpaceOptions,
  ): Promise<void> {
    const rec = this.currentId ? this.threads.get(this.currentId) : undefined;
    if (rec && isTurnBusy(rec.turns[rec.turns.length - 1])) {
      const ctrl = rec.ctrl;
      rec.ctrl = null;
      rec.runSeq += 1;
      ctrl?.abort();
      const last = rec.turns[rec.turns.length - 1];
      if (last && isTurnBusy(last)) {
        rec.turns = rec.turns.map((t) =>
          t.id === last.id ? { ...t, phase: "error", error: "Stopped for your follow-up.", stopped: true } : t,
        );
      }
      this.emit();
      await this.runInThread(rec.conversationId, question, objectId, source, files, extra, spaceOpts);
      return;
    }
    await this.run(question, objectId, source, files, extra, spaceOpts);
  }

  /** Promote a queued follow-up card to steer immediately (stops the active run). */
  async sendQueuedNow(queueId: string): Promise<void> {
    const rec = this.currentId ? this.threads.get(this.currentId) : undefined;
    if (!rec) return;
    const item = rec.queue.find((q) => q.id === queueId);
    if (!item) return;
    rec.queue = rec.queue.filter((q) => q.id !== queueId);
    this.emit();
    await this.steer(item.question, item.objectId, item.source, item.files, item.extra, {
      promptPrefix: item.promptPrefix,
      spaceLabel: item.spaceLabel,
    });
  }

  seed(
    prior: { question: string; answer: Answer | null; withheld?: string | null; rechecked?: string | null; ended?: AskTurnEnded | null }[],
    opts?: { conversationId?: string; activeRun?: AskActiveRun | null; interruptedRun?: AskInterruptedRun | null },
  ): void {
    const restored: Turn[] = prior.map((t) => {
      const parsed = stripPortedContextPrefix(t.question);
      const qText = parsed.cleanQuestion || t.question;
      const badge = parsed.portedBadge ? { spaceLabel: parsed.portedBadge } : {};
      if (!t.answer && t.ended) return { id: newId(), ...endedTurn(qText, t.ended), ...badge };
      return t.answer
        ? { id: newId(), question: qText, phase: "done", streamed: t.answer.direct_answer, answer: t.answer, ...(t.rechecked ? { rechecked: t.rechecked } : {}), ...badge }
        : { id: newId(), question: qText, phase: "error", streamed: "", error: t.withheld ?? "Ask again to see this answer.", notice: "withheld", ...badge };
    });
    const cid = opts?.conversationId ?? opts?.activeRun?.conversation_id ?? conversationOf(restored) ?? newConversationId();
    const existing = this.threads.get(cid);
    // Never clobber a conversation that is already actively streaming in this tab.
    if (existing && isTurnBusy(existing.turns[existing.turns.length - 1])) {
      this.currentId = cid;
      this.rememberCurrent();
      this.emit();
      return;
    }

    const active = opts?.activeRun ?? null;
    // a question whose answer a restart of the Workbench cut off: said, with the question kept
    // and a way to ask it again (never a conversation that silently lost its last question)
    const cut = active ? null : (opts?.interruptedRun ?? null);
    if (cut) {
      const parsedCut = stripPortedContextPrefix(cut.question);
      restored.push({
        id: newId(),
        question: parsedCut.cleanQuestion || cut.question,
        phase: "error",
        streamed: "",
        error: cut.still_running ? RUN_STILL_FINISHING : RUN_INTERRUPTED_ERROR,
        retryLabel: "Resend",
        ...(parsedCut.portedBadge ? { spaceLabel: parsedCut.portedBadge } : {}),
      });
    }
    let activeTurnId: string | null = null;
    if (active) {
      activeTurnId = newId();
      const parsedActive = stripPortedContextPrefix(active.question);
      restored.push({
        id: activeTurnId,
        question: parsedActive.cleanQuestion || active.question,
        phase: active.streamed ? "streaming" : "thinking",
        status: active.status ?? undefined,
        // every step the run has said; its start comes with the reattached stream (run clock)
        steps: active.steps && active.steps.length > 0 ? [...active.steps] : undefined,
        streamed: active.streamed ?? "",
        simple: !!active.simple,
        ...(parsedActive.portedBadge ? { spaceLabel: parsedActive.portedBadge } : {}),
      });
    }

    const title = (restored[0]?.question || stripPortedContextPrefix(active?.question || "").cleanQuestion || "Untitled").trim().slice(0, 120);
    const rec: ThreadRecord = {
      conversationId: cid,
      title,
      startedAt: active?.started_at ?? new Date().toISOString(),
      turns: restored,
      queue: existing?.queue ?? [],
      ctrl: null,
      runSeq: (existing?.runSeq ?? 0) + 1,
    };
    this.threads.set(cid, rec);
    this.currentId = cid;
    this.touchThread(cid);
    this.rememberCurrent();

    const attachFn = optionalApi("attachAskRun");
    if (active && activeTurnId && attachFn) {
      const c = new AbortController();
      rec.ctrl = c;
      const seq = rec.runSeq;
      this.emit();
      void this.consume(cid, activeTurnId, seq, c, (signal) => attachFn(cid, signal), true);
      return;
    }
    this.emit();
  }
}

const stores = new Map<string, ThreadStore>();
function storeFor(scope = "ask"): ThreadStore {
  let s = stores.get(scope);
  if (!s) {
    s = new ThreadStore(scope);
    stores.set(scope, s);
  }
  return s;
}

// Conversations (and their live streams) end only with the person: a moved door or a refused
// session header drops kept reads (`reads`), never a running Ask (it blanked 3 of 3 long runs
// on 12-01; the server run went on and its answer showed only after a reload).
onSessionReset((reason) => {
  if (reason === "reads") return;
  for (const s of stores.values()) s.clearAll();
});

/** Test-only helper to reset the module-level Ask stores between unit tests. */
export function resetThreadStoreForTests(): void {
  for (const s of stores.values()) s.clearAll();
  stores.clear();
}

/** Reactive summary of Ask conversations running in the background (for nav + chat rail pulsing dots). */
export function useAskRunning(): {
  anyRunning: boolean;
  runningIds: ReadonlySet<string>;
  runningChats: readonly RunningChatInfo[];
  currentId: string | null;
} {
  const store = storeFor("ask");
  const snap = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);
  return {
    anyRunning: snap.anyRunning,
    runningIds: snap.runningIds,
    runningChats: snap.runningChats,
    currentId: snap.currentId,
  };
}

export function useThread(scope = "ask") {
  const store = storeFor(scope);
  const snap = useSyncExternalStore(store.subscribe, store.getSnapshot, store.getSnapshot);

  /** Ask; `objectId` scopes the question to one record (a pick, or an object page),
   *  `source` to one document (a mail, attachment or file the reader has open); `extra`
   *  carries the page's context and an instruction's continuation (the one box's "do"). */
  const run = useCallback(
    (
      question: string,
      objectId?: string,
      source?: string,
      files: Attachment[] = [],
      extra: AskRunExtra = {},
      spaceOpts?: RunSpaceOptions,
    ) => store.run(question, objectId, source, files, extra, spaceOpts),
    [store],
  );

  /** Queue a follow-up inside the stream while a turn is running (or run at once if idle). */
  const queue = useCallback(
    (
      question: string,
      objectId?: string,
      source?: string,
      files: Attachment[] = [],
      extra: AskRunExtra = {},
      spaceOpts?: RunSpaceOptions,
    ) => store.queueFollowUp(question, objectId, source, files, extra, spaceOpts),
    [store],
  );

  /** Stop the active run cleanly and submit a steering follow-up right away. */
  const steer = useCallback(
    (
      question: string,
      objectId?: string,
      source?: string,
      files: Attachment[] = [],
      extra: AskRunExtra = {},
      spaceOpts?: RunSpaceOptions,
    ) => store.steer(question, objectId, source, files, extra, spaceOpts),
    [store],
  );

  const removeQueued = useCallback((queueId: string) => store.removeQueued(queueId), [store]);
  const sendQueuedNow = useCallback((queueId: string) => store.sendQueuedNow(queueId), [store]);

  /** Send a turn's request again exactly as it was (its scope, page context and attachments). */
  const retry = useCallback(
    (t: Turn) =>
      store.run(t.question, t.request?.objectId, t.request?.source, t.request?.files ?? [], t.request?.extra ?? {}, {
        promptPrefix: t.request?.promptPrefix,
        spaceLabel: t.request?.spaceLabel,
      }),
    [store],
  );

  /** The same question again, thought through (AskRequest.deep): its scope, page context and files as it was asked. */
  const deeper = useCallback(
    (t: Turn) =>
      store.run(
        t.question,
        t.request?.objectId,
        t.request?.source,
        t.request?.files ?? [],
        { ...(t.request?.extra ?? {}), deep: true },
        { promptPrefix: t.request?.promptPrefix, spaceLabel: t.request?.spaceLabel },
      ),
    [store],
  );

  /** A suggested follow-up: asked in the same scope as the turn it follows (not its files). */
  const followUp = useCallback(
    (next: string, from: Turn) => {
      // a new question: never the reply to a question asked back
      const extra = { ...(from.request?.extra ?? {}) };
      delete extra.clarified;
      return store.run(next, from.request?.objectId, from.request?.source, [], extra, {
        promptPrefix: from.request?.promptPrefix,
        spaceLabel: from.request?.spaceLabel,
      });
    },
    [store],
  );

  const stop = useCallback(() => store.stop(), [store]);
  const reset = useCallback(() => store.reset(), [store]);
  const select = useCallback((conversationId: string) => store.select(conversationId), [store]);
  const claimUrlKey = useCallback((key: string) => store.claimUrlKey(key), [store]);

  /** Reopen a session's earlier turns as they were answered (a "continue" from the work log);
   *  a turn whose source is no longer open to you shows why instead of its answer. */
  const seed = useCallback(
    (
      prior: { question: string; answer: Answer | null; withheld?: string | null; rechecked?: string | null; ended?: AskTurnEnded | null }[],
      opts?: { conversationId?: string; activeRun?: AskActiveRun | null; interruptedRun?: AskInterruptedRun | null },
    ) => store.seed(prior, opts),
    [store],
  );

  return {
    turns: snap.turns,
    queued: snap.queued,
    run,
    queue,
    steer,
    removeQueued,
    sendQueuedNow,
    retry,
    deeper,
    followUp,
    stop,
    reset,
    busy: snap.busy,
    seed,
    select,
    claimUrlKey,
    conversationId: snap.currentId,
    runningIds: snap.runningIds,
  };
}
