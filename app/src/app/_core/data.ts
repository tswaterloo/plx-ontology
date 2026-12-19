"use client";

// The real reads behind Home and Assist, shaped once for every direction: what needs you,
// last week's figures, monthly series from the governed measures, meetings with repeats
// folded into one row, Assist's jobs and the messages and tasks it found. No sample data.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "@/components/auth";
import { isPutAway } from "@/lib/actions";
import {
  getActionStates,
  getAssistJobs,
  getAssistWorkflows,
  getAutopilotDrafts,
  getHomeNeeds,
  getInsight,
  getSuggestions,
  getUpcomingMeetings,
  invalidateAssistCaches,
  peekFresh,
  peekPane,
  peekSessionFresh,
  type AssistJob,
  type AssistJobs,
  type AssistWorkflows,
  type DraftList,
  type PreparedItem,
} from "@/lib/api";
import type {
  ActionResult,
  Brief,
  CalendarStatus,
  HomeNeedItem,
  HomeNeeds,
  ProactiveSuggestion,
  SuggestionDraft,
  Suggestions,
  UpcomingMeeting,
} from "@/lib/types";
import { viewingAs } from "@/lib/view-as";
import { formatPersonName } from "@/lib/format";
import { useLoad } from "../(main)/live";

export type Point = { month: string; value: number; partial: boolean };
export type Series = { id: string; title: string; unit: "CAD" | "count"; points: Point[]; definition: string; asOf: string | null; sql: string | null };

const monthFmt = new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", timeZone: "America/Toronto" });
const todFmt = new Intl.DateTimeFormat("en-US", { hour: "numeric", minute: "2-digit", timeZone: "America/Toronto" });
const thisMonth = () => monthFmt.format(new Date()).slice(0, 7);

/** A governed measure as a monthly series. The first month is dropped when it is a partial
 *  start of the records (under a quarter of the median), and the current month is marked
 *  partial, so a chart never draws a fake fall at either end. */
export async function readSeries(id: string, signal: AbortSignal): Promise<Series> {
  const r = await getInsight(id, signal);
  const cols = (r.columns ?? []) as string[];
  const cur = cols.findIndex((c) => /currency/.test(c));
  const v = cols.indexOf("value");
  const rows = ((r.rows ?? []) as string[][]).filter((x) => cur < 0 || x[cur] === "CAD");
  let points = rows.map((x) => ({ month: String(x[0]).slice(0, 7), value: Number(x[v]), partial: String(x[0]).slice(0, 7) === thisMonth() }));
  const sorted = [...points].map((p) => p.value).sort((a, b) => a - b);
  const median = sorted[Math.floor(sorted.length / 2)] ?? 0;
  if (points.length > 3 && points[0].value < median / 4) points = points.slice(1);
  const m = r.measure as { name?: string; definition?: string } | null;
  return { id, title: m?.name ?? r.title, unit: cur >= 0 ? "CAD" : "count", points, definition: m?.definition ?? "", asOf: (r.as_of as string) ?? null, sql: (r.sql as string) ?? null };
}

export type Meeting = { key: string; title: string; start: string; end: string; next: string[]; repeats: boolean; where: string | null; organizer: string | null; people: number; brief: string | null; raw?: UpcomingMeeting };

/** Upcoming meetings with a repeating series folded into one row (same title, same time of day). */
export function foldMeetings(list: ({ start: string; end: string; location?: string | null; organizer?: { name?: string | null } | null; attendees?: unknown[]; brief_url?: string | null; object: { label: string; type?: string; object_id?: string } } & Partial<Omit<UpcomingMeeting, "object">>)[]): Meeting[] {
  const tod = (iso: string) => {
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return iso || "";
    try {
      return todFmt.format(dt);
    } catch {
      return iso || "";
    }
  };
  const out = new Map<string, Meeting>();
  for (const m of [...list].sort((a, b) => a.start.localeCompare(b.start))) {
    const key = `${m.object.label}|${tod(m.start)}`;
    const seen = out.get(key);
    if (seen) { seen.next.push(m.start); seen.repeats = true; continue; }
    out.set(key, { key, title: m.object.label, start: m.start, end: m.end, next: [], repeats: false, where: m.location ?? null, organizer: m.organizer?.name ?? null, people: (m.attendees ?? []).length, brief: m.brief_url ?? null, raw: m.object.object_id ? (m as UpcomingMeeting) : undefined });
  }
  return [...out.values()];
}

export type NeedFilter = "you" | "customers" | "quality" | "waiting" | "other" | "all";
export const NEED_LABELS: Record<NeedFilter, string> = { you: "Needs you", customers: "Customers ordering less", quality: "Quality holds", waiting: "Waiting on others", other: "Late orders and other alerts", all: "Everything" };

const PRICING_ALERT_KINDS = new Set([
  "price_below_cost",
  "price_below_typical",
  "negative_margin",
  "margin_erosion",
  "customer_price_drop",
]);

export const isPricingAlert = (i: HomeNeedItem) =>
  i.kind === "alert" && Boolean(i.alert_kind && PRICING_ALERT_KINDS.has(i.alert_kind));

/** What counts as a decision for you: a reply or a task someone is waiting on you for. Pricing alerts
 *  are their own Home section and quality holds theirs. ONE rule: the Home Decisions section, the
 *  sidebar Home badge and the server's `home_decisions` (operator_api/backend_screens.py) all count it,
 *  so the numbers agree on every page (12-01 walk: Home 77 vs 8). */
export const isDecision = (i: HomeNeedItem) => i.kind === "reply" || i.kind === "task";

const NOOP = () => {};
const EMPTY_WEEK = { data: null as Brief | null, error: null as string | null, loading: false, retry: NOOP, set: NOOP as (d: Brief | null) => void };
const EMPTY_SERIES = { data: [] as (Series | null)[], error: null as string | null, loading: false, retry: NOOP, set: NOOP as (d: (Series | null)[]) => void };

export function useHome() {
  const needs = useLoad(
    (s) => getHomeNeeds(s),
    [],
    () => peekFresh?.<HomeNeeds>("/api/home/needs") ?? peekSessionFresh?.<HomeNeeds>("/api/home/needs", 30_000),
  );
  const [calendarStatus, setCalendarStatus] = useState<CalendarStatus | null>(null);
  const [calendarNote, setCalendarNote] = useState<string | null>(null);
  const meetings = useLoad(async (s) => {
    if (viewingAs()) {
      setCalendarStatus(null);
      setCalendarNote(null);
      return [] as Meeting[];
    }
    const res = await getUpcomingMeetings(s);
    setCalendarStatus(res.calendar_status ?? null);
    setCalendarNote(res.calendar_note ?? null);
    return foldMeetings((res.meetings ?? []) as Parameters<typeof foldMeetings>[0]);
  });
  const jobs = useLoad(
    (s) => {
      if (viewingAs()) return Promise.resolve({ status: "ok", reason: "", jobs: [] } as Awaited<ReturnType<typeof getAssistJobs>>);
      return getAssistJobs(s);
    },
    [],
    () => (viewingAs() ? undefined : peekFresh?.<AssistJobs>("/api/assist/jobs") ?? peekSessionFresh?.<AssistJobs>("/api/assist/jobs", 30_000)),
  );
  const [gone, setGone] = useState<Set<string>>(new Set());
  const items = useMemo(
    () => (needs.data?.items ?? []).filter((i) => !gone.has(i.id) && !isEmptyNeedShell(i)),
    [needs.data, gone],
  );
  const groups = useMemo<Record<NeedFilter, HomeNeedItem[]>>(() => {
    const you = items.filter(isDecision);
    const customers = items.filter((i) => i.kind === "alert" && i.object_type === "Customer" && !isPricingAlert(i));
    const quality = items.filter((i) => i.object_type === "Batch");
    const waiting = items.filter((i) => i.kind === "waiting");
    const named = new Set([...you, ...customers, ...quality, ...waiting]);
    // every current item the server sent lands in exactly one group: late orders and alerts
    // about anything else are "other", never dropped
    return { you, customers, quality, waiting, other: items.filter((i) => !named.has(i)), all: items };
  }, [items]);
  const ready = useMemo(() => (jobs.data?.jobs ?? []).filter((j) => j.pieces.some((p) => p.status === "prepared" && !p.decision)), [jobs.data]);
  const workingCount = useMemo(
    () => (jobs.data?.jobs ?? []).filter((j) => j.status === "queued" || j.status === "running").length,
    [jobs.data],
  );
  useEffect(() => {
    if (workingCount === 0 || viewingAs()) return;
    const ctl = new AbortController();
    const t = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      getAssistJobs(ctl.signal, true).then((d) => !ctl.signal.aborted && jobs.set(d), () => {});
    }, 5000);
    return () => {
      clearInterval(t);
      ctl.abort();
    };
  }, [workingCount]); // eslint-disable-line react-hooks/exhaustive-deps
  return {
    needs, week: EMPTY_WEEK, meetings, calendarStatus, calendarNote, jobs, series: EMPTY_SERIES, groups, figures: [] as NonNullable<Brief["sections"][number]["figures"]>, late: undefined as Brief["sections"][number] | undefined, ready, weekTitle: "",
    hide: (id: string) => setGone((g) => new Set(g).add(id)),
    unhide: (id: string) => setGone((g) => { const n = new Set(g); n.delete(id); return n; }),
  };
}

export type Sel =
  | { kind: "job"; id: string }
  | { kind: "item"; id: string }
  | { kind: "suggestion"; id: string };

export type Step = { at: string; who: string; what: string; detail?: string; tone?: "done" | "refused" | "info" };

export type ActedStatus = "completed" | "snoozed" | "dismissed";
export type ActedItem = {
  item: PreparedItem;
  status: ActedStatus;
  at: string;
  until?: string;
  label: string;
};

const HISTORY_STORAGE_KEY = "workbench.assist.history.v1";

function readStoredHistory(scope: string): ActedItem[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.sessionStorage.getItem(`${HISTORY_STORAGE_KEY}:${scope}`);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? (parsed as ActedItem[]).slice(0, 100) : [];
  } catch {
    return [];
  }
}

function writeStoredHistory(scope: string, list: ActedItem[]): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(`${HISTORY_STORAGE_KEY}:${scope}`, JSON.stringify(list.slice(0, 100)));
  } catch {
    // ignore quota / private window
  }
}

/* ---------- Entity & deduplication helpers for Assist's 4-tab layout ---------- */
const DEDUPE_ENTITY_RE = /\b(BC-\d{5}[A-Z]?|AO-\d{5}[A-Z]?|OR\d{10}|QT\d{10}|SO[- ]?\d{5,7}|IN\d{10}|PO[- ]?\d{3,7}|TASK-\d{2,7})\b/gi;

function normalizeEntityCode(raw: string): string {
  return raw.toUpperCase().replace(/[\s-]+/g, "");
}

function extractEntityCodes(text: string): string[] {
  const out = new Set<string>();
  for (const m of text.matchAll(DEDUPE_ENTITY_RE)) {
    out.add(normalizeEntityCode(m[1]));
  }
  return [...out];
}

function normalizeFingerprint(text: string): string {
  return text
    .toLowerCase()
    .replace(/^(re|fw|fwd|remind me to follow up|follow up|draft the reply|reply to):\s*/gi, "")
    .replace(/[^a-z0-9\s]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, 64);
}

/** True when a ProactiveSuggestion already has a ready-to-send draft (recipient email or internal). */
export function isSuggestionReadyToSend(s: ProactiveSuggestion): boolean {
  if (!s.draft) return false;
  if (s.draft.audience === "internal") return true;
  const to = s.draft.to as SuggestionDraft["to"] | string | string[] | null | undefined;
  if (!to) return false;
  if (typeof to === "string") return to.includes("@");
  if (Array.isArray(to)) return to.some((x) => typeof x === "string" && x.includes("@"));
  return Boolean(to.address?.trim() && to.address.includes("@"));
}

export type DeduplicatedAssistQueues = {
  readyJobs: AssistJob[];
  workingJobs: AssistJob[];
  finishedJobs: AssistJob[];
  /** Everything whose next move is the reader's (asks, decisions, to-dos, promises they made), drafted or not. */
  readyItems: PreparedItem[];
  readySuggestions: ProactiveSuggestion[];
  /** What the reader is waiting on someone else for (matter kind ``wait``). */
  waitingItems: PreparedItem[];
  /** The job started from each listed card (card id -> job): its progress is shown on the card's own row. */
  jobByItem: Map<string, AssistJob>;
};

/**
 * Unifies and deduplicates Assist Jobs, Proactive Suggestions, and Messages/Tasks across the 4
 * primary queues (`Needs you`, `Waiting on others`, `Assist is working`, `Done`) so one matter
 * never shows up multiple times across tabs. Needs you is one list whether or not a draft
 * happens to exist yet (walk 12-02: "Ready" vs "Inbox" split one list and people had to check both).
 */
export function dedupeAssistQueues(args: {
  jobs: AssistJob[];
  items: PreparedItem[];
  suggestions?: ProactiveSuggestion[];
  actionStates?: Record<string, ActionResult>;
  dismissedSuggestions?: Set<string>;
}): DeduplicatedAssistQueues {
  const { jobs, items, suggestions = [], actionStates = {}, dismissedSuggestions } = args;

  const itemIds = new Set(items.map((it) => it.item_id));
  // A job started from a card (``from_item``, set when the person handed it over) is that card's
  // progress, not a second row: the card stays, the job is shown on it. Newest job wins a card.
  const jobByItem = new Map<string, AssistJob>();
  for (const j of jobs) {
    if (j.from_item && itemIds.has(j.from_item) && !jobByItem.has(j.from_item)) jobByItem.set(j.from_item, j);
  }
  const onCard = (j: AssistJob) => Boolean(j.from_item && jobByItem.get(j.from_item) === j);
  const everReadyJobs = jobs.filter((j) => j.pieces.some((p) => p.status === "prepared" && !p.decision));
  const readyJobs = everReadyJobs.filter((j) => !onCard(j));
  const workingJobs = jobs.filter((j) => j.status === "queued" || j.status === "running");
  const activeJobIds = new Set([...everReadyJobs, ...workingJobs].map((j) => j.job_id));
  const finishedJobs = jobs.filter((j) => !activeJobIds.has(j.job_id));

  // Collect entity codes & normalized titles covered by active jobs (ready or running).
  const activeJobEntities = new Set<string>();
  const activeJobTitles = new Set<string>();
  for (const j of [...everReadyJobs, ...workingJobs]) {
    const clean = jobTitle(j.text);
    const fp = normalizeFingerprint(clean);
    if (fp.length >= 12) activeJobTitles.add(fp);
    const blob = `${j.text} ${j.summary ?? ""} ${j.pieces.map((p) => `${p.title} ${p.summary ?? ""}`).join(" ")}`;
    for (const code of extractEntityCodes(blob)) activeJobEntities.add(code);
  }

  const coveredByActiveJob = (text: string, titleText: string): boolean => {
    const fp = normalizeFingerprint(titleText);
    if (fp.length >= 12) {
      for (const jt of activeJobTitles) {
        if (jt === fp || (fp.length >= 18 && (jt.includes(fp) || fp.includes(jt)))) return true;
      }
    }
    const codes = extractEntityCodes(text);
    return codes.length > 0 && codes.some((c) => activeJobEntities.has(c));
  };

  // Separate PreparedItems into Ready (prepared draft reply / your_call) vs Inbox & Tasks,
  // suppressing duplicates already owned by an active Assist Job.
  const readyItems: PreparedItem[] = [];
  const waitingItems: PreparedItem[] = [];
  const readyItemEntities = new Set<string>();
  const readyItemTitles = new Set<string>();

  for (const it of items) {
    if (isEmptyPreparedShell(it)) continue;
    const title = itemTitle(it);
    const blob = `${it.subject ?? ""} ${it.summary ?? ""} ${it.ask ?? ""} ${title}`;
    // a card with a job of its own stays (the job is shown on it); only a card some job's words
    // happen to match is folded into that job
    if (!jobByItem.has(it.item_id) && coveredByActiveJob(blob, title)) continue;

    const isDraftReady =
      (it.kind === "reply" || it.kind === "your_call") &&
      ((it.body ?? "").trim().length > 0 || (it.options ?? []).length > 0);
    if (it.matter_kind === "wait") {
      waitingItems.push(it);
    } else if (isDraftReady) {
      readyItems.push(it);
      const fp = normalizeFingerprint(title);
      if (fp.length >= 12) readyItemTitles.add(fp);
      for (const c of extractEntityCodes(blob)) readyItemEntities.add(c);
    } else if (it.kind === "reply" || it.kind === "your_call" || it.kind === "todo" || it.kind === "job") {
      readyItems.push(it);
    }
  }

  // Filter Proactive Suggestions to ready-to-send, non-put-away items not already represented by
  // an active Assist Job or ready PreparedItem.
  const seenSuggestionEntities = new Set<string>([...activeJobEntities, ...readyItemEntities]);
  const readySuggestions: ProactiveSuggestion[] = [];
  for (const s of suggestions) {
    if (dismissedSuggestions?.has(s.id) || isPutAway(actionStates[s.id])) continue;
    if (!isSuggestionReadyToSend(s)) continue;
    const head = s.headline || s.subject?.label || "";
    const blob = `${head} ${s.subject?.label ?? ""} ${s.subject?.object_id ?? ""} ${s.draft?.subject ?? ""}`;
    const codes = extractEntityCodes(blob);
    const fp = normalizeFingerprint(head);
    const dupByCode = codes.length > 0 && codes.some((c) => seenSuggestionEntities.has(c));
    const dupByTitle =
      fp.length >= 12 &&
      ([...activeJobTitles, ...readyItemTitles].some((t) => t === fp || (fp.length >= 18 && (t.includes(fp) || fp.includes(t)))));
    if (dupByCode || dupByTitle) continue;
    readySuggestions.push(s);
    for (const c of codes) seenSuggestionEntities.add(c);
  }

  return { readyJobs, workingJobs, finishedJobs, readyItems, readySuggestions, waitingItems, jobByItem };
}

/** How many rows Assist's "Needs you" lists: the ready jobs, one row per conversation of the
 *  items whose next move is the reader's (``foldConversations``: an item with no thread is its
 *  own row) and the ready suggestions. The one count: the Needs you tab and the sidebar badge
 *  both say it (12-18 walk: the badge said 5 on Home, 24 on Assist). */
export function needsYouCount(q: Pick<DeduplicatedAssistQueues, "readyJobs" | "readyItems" | "readySuggestions">): number {
  const threads = new Set<string>();
  let single = 0;
  for (const i of q.readyItems) {
    if (i.thread) threads.add(i.thread);
    else single += 1;
  }
  return q.readyJobs.length + threads.size + single + q.readySuggestions.length;
}

/** The sidebar's Assist count away from the Assist page: the same reads and the same queues
 *  as ``useAssist`` (``dedupeAssistQueues`` then ``needsYouCount``), the items the reader acted
 *  on in this session left out as there. Undefined until every read is in (no number rather
 *  than a different one); ``enabled`` false reads nothing. */
export function useAssistNeedsYouCount(enabled: boolean): number | undefined {
  const scope = viewingAs()?.key ?? "me";
  const off = () => Promise.resolve(null);
  const jobs = useLoad<AssistJobs | null>(
    (s) => (enabled ? getAssistJobs(s) : off()),
    [scope, enabled],
    () => (!enabled || viewingAs() ? undefined : peekFresh?.<AssistJobs>("/api/assist/jobs") ?? peekSessionFresh?.<AssistJobs>("/api/assist/jobs", 30_000)),
  );
  const items = useLoad<DraftList | null>(
    (s) => (enabled ? getAutopilotDrafts(s) : off()),
    [scope, enabled],
    () => (!enabled || viewingAs() ? undefined : peekFresh?.<DraftList>("/api/autopilot/drafts")),
  );
  const suggestions = useLoad<Suggestions | null>(
    (s) => (enabled ? getSuggestions(s, true) : off()),
    [scope, enabled],
    () => (!enabled || viewingAs() ? undefined : peekFresh?.<Suggestions>("/api/suggestions")),
  );
  const states = useLoad<Record<string, ActionResult> | null>(
    (s) => (enabled && !viewingAs() ? getActionStates(s).then((r) => r.cards ?? {}) : Promise.resolve(enabled ? {} : null)),
    [scope, enabled],
  );
  return useMemo(() => {
    if (!enabled || !jobs.data || !items.data || !suggestions.data || !states.data) return undefined;
    const gone = new Set(readStoredHistory(scope).map((h) => h.item.item_id));
    return needsYouCount(
      dedupeAssistQueues({
        jobs: jobs.data.jobs ?? [],
        items: (items.data.items ?? []).filter((i) => !gone.has(i.item_id)),
        suggestions: suggestions.data.items ?? [],
        actionStates: states.data,
      }),
    );
  }, [enabled, scope, jobs.data, items.data, suggestions.data, states.data]);
}

export function useAssist(opts?: { onJobReady?: (job: AssistJob) => void }) {
  const onJobReadyRef = useRef(opts?.onJobReady);
  onJobReadyRef.current = opts?.onJobReady;

  const scope = viewingAs()?.key ?? "me";

  // A failed read is an error the page says (with Retry), never an empty list: an empty list
  // reads as "nothing needs you" (walk 12-02: 0/0/0/0 shown on a 502 and while still loading).
  const jobs = useLoad(
    (s) => getAssistJobs(s),
    [scope],
    () => (viewingAs() ? undefined : peekFresh?.<AssistJobs>("/api/assist/jobs") ?? peekSessionFresh?.<AssistJobs>("/api/assist/jobs", 30_000)),
  );
  // The list is the last 14 days by default (the server counts the rest as ``older``);
  // "show older" reads every age, so nothing is out of reach (display paging, said).
  const [allAges, setAllAges] = useState(false);
  const items = useLoad(
    (s) =>
      getAutopilotDrafts(s, allAges).catch((e) => {
        if (s.aborted) throw e;
        return new Promise<void>((r) => {
          const timer = setTimeout(r, 1500);
          s.addEventListener("abort", () => { clearTimeout(timer); r(); }, { once: true });
        }).then(() => {
          if (s.aborted) throw e;
          return getAutopilotDrafts(s, allAges);
        });
      }),
    [scope, allAges],
    () => (viewingAs() || allAges ? undefined : peekFresh?.<DraftList>("/api/autopilot/drafts")),
  );
  const suggestions = useLoad(
    (s) => getSuggestions(s, true),
    [scope],
    () => (viewingAs() ? undefined : peekFresh?.<Suggestions>("/api/suggestions")),
  );
  const [actionStates, setActionStates] = useState<Record<string, ActionResult>>({});
  const [dismissedSuggestions, setDismissedSuggestions] = useState<Set<string>>(() => new Set());
  useEffect(() => {
    if (viewingAs()) return;
    const c = new AbortController();
    getActionStates(c.signal).then((r) => !c.signal.aborted && setActionStates(r.cards ?? {}), () => {});
    return () => c.abort();
  }, []);

  const workflows = useLoad(
    (s) => {
      if (viewingAs()) return Promise.resolve({ status: "ok", workflows: [], templates: [], routines: [] } as unknown as Awaited<ReturnType<typeof getAssistWorkflows>>);
      return getAssistWorkflows(s).catch((e) => {
        if (s.aborted) throw e;
        return new Promise<void>((r) => {
          const timer = setTimeout(r, 1500);
          s.addEventListener("abort", () => { clearTimeout(timer); r(); }, { once: true });
        }).then(() => {
          if (s.aborted) throw e;
          return getAssistWorkflows(s);
        });
      });
    },
    [],
    () => (viewingAs() ? undefined : peekFresh?.<AssistWorkflows>("/api/assist/workflows") ?? peekSessionFresh?.<AssistWorkflows>("/api/assist/workflows", 30_000)),
  );

  const [historyItems, setHistoryItems] = useState<ActedItem[]>(() => readStoredHistory(scope));
  const [gone, setGone] = useState<Set<string>>(() => new Set(readStoredHistory(scope).map((h) => h.item.item_id)));
  const [steps, setSteps] = useState<Record<string, Step[]>>({});

  useEffect(() => {
    const stored = readStoredHistory(scope);
    setHistoryItems(stored);
    setGone(new Set(stored.map((h) => h.item.item_id)));
  }, [scope]);

  const list = useMemo(() => jobs.data?.jobs ?? [], [jobs.data]);
  const rawItems = useMemo(() => items.data?.items ?? [], [items.data]);
  const all = useMemo(() => rawItems.filter((i) => !gone.has(i.item_id)), [rawItems, gone]);
  const allSuggestions = useMemo(() => suggestions.data?.items ?? [], [suggestions.data]);

  const deduped = useMemo(
    () =>
      dedupeAssistQueues({
        jobs: list,
        items: all,
        suggestions: allSuggestions,
        actionStates,
        dismissedSuggestions,
      }),
    [list, all, allSuggestions, actionStates, dismissedSuggestions],
  );

  const jobFor = useCallback(
    (itemId?: string | null) => (itemId ? deduped.jobByItem.get(itemId) ?? null : null),
    [deduped],
  );
  const ready = deduped.readyJobs;
  const working = deduped.workingJobs;
  const finished = deduped.finishedJobs;
  const replies = useMemo(() => all.filter((i) => i.kind === "reply" || i.kind === "your_call"), [all]);
  const todos = useMemo(() => all.filter((i) => i.kind === "todo"), [all]);

  // Detect running/queued -> ready/finished transitions and fire completion callback + invalidate sidebar cache.
  const prevStatusRef = useRef<Map<string, string>>(new Map());
  useEffect(() => {
    const prev = prevStatusRef.current;
    const next = new Map<string, string>();
    let anyCompleted = false;
    for (const j of list) {
      next.set(j.job_id, j.status);
      const was = prev.get(j.job_id);
      const wasRunning = was === "queued" || was === "running";
      const isNowDone = j.status === "finished" || readyCount(j) > 0;
      if (wasRunning && isNowDone) {
        anyCompleted = true;
        onJobReadyRef.current?.(j);
      }
    }
    prevStatusRef.current = next;
    if (anyCompleted) {
      invalidateAssistCaches();
    }
  }, [list]);

  // While a job is working, poll every 5 seconds (quietly) so its work shows up in Ready for you without a reload.
  const busy = working.length > 0;
  useEffect(() => {
    if (!busy || viewingAs()) return;
    const ctl = new AbortController();
    const t = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      getAssistJobs(ctl.signal, true).then((d) => !ctl.signal.aborted && jobs.set(d), () => {});
    }, 5000);
    return () => {
      clearInterval(t);
      ctl.abort();
    };
  }, [busy]); // eslint-disable-line react-hooks/exhaustive-deps

  const hide = useCallback((id: string) => {
    setGone((g) => new Set(g).add(id));
  }, []);

  const unhide = useCallback((id: string) => {
    setGone((g) => {
      const n = new Set(g);
      n.delete(id);
      return n;
    });
  }, []);

  const recordAction = useCallback(
    (item: PreparedItem, status: ActedStatus, label: string, until?: string) => {
      setGone((g) => new Set(g).add(item.item_id));
      setHistoryItems((prev) => {
        const entry: ActedItem = { item, status, at: new Date().toISOString(), until, label };
        const next = [entry, ...prev.filter((x) => x.item.item_id !== item.item_id)].slice(0, 100);
        writeStoredHistory(scope, next);
        return next;
      });
    },
    [scope],
  );

  const restore = useCallback(
    (id: string) => {
      setGone((g) => {
        const n = new Set(g);
        n.delete(id);
        return n;
      });
      setHistoryItems((prev) => {
        const next = prev.filter((x) => x.item.item_id !== id);
        writeStoredHistory(scope, next);
        return next;
      });
    },
    [scope],
  );

  const markSuggestionState = useCallback((r: ActionResult) => {
    setActionStates((prev) => ({ ...prev, [r.card_id]: r }));
    invalidateAssistCaches();
  }, []);

  const dismissSuggestion = useCallback((id: string) => {
    setDismissedSuggestions((prev) => new Set(prev).add(id));
  }, []);

  const restoreSuggestion = useCallback((id: string) => {
    setDismissedSuggestions((prev) => {
      const next = new Set(prev);
      next.delete(id);
      return next;
    });
  }, []);

  return {
    jobs,
    items,
    allAges,
    setAllAges,
    suggestions,
    workflows,
    list,
    ready,
    working,
    finished,
    replies,
    todos,
    readyItems: deduped.readyItems,
    readySuggestions: deduped.readySuggestions,
    waitingItems: deduped.waitingItems,
    actionStates,
    historyItems,
    steps,
    put: (j: AssistJob) => jobs.set({ ...(jobs.data ?? { status: "ok", reason: "" }), jobs: list.map((x) => (x.job_id === j.job_id ? j : x)) }),
    add: (j: AssistJob) => jobs.set({ ...(jobs.data ?? { status: "ok", reason: "" }), jobs: [j, ...list] }),
    step: (id: string) => (s: Step) => setSteps((m) => ({ ...m, [id]: [...(m[id] ?? []), s] })),
    hide,
    unhide,
    recordAction,
    restore,
    markSuggestionState,
    dismissSuggestion,
    restoreSuggestion,
    job: (id?: string | null) => list.find((j) => j.job_id === id) ?? null,
    /** The job started from this card, if any (shown on the card's row and detail). */
    jobFor,
    item: (id?: string | null) =>
      all.find((i) => i.item_id === id) ??
      historyItems.find((h) => h.item.item_id === id)?.item ??
      rawItems.find((i) => i.item_id === id) ??
      null,
    suggestion: (id?: string | null) => allSuggestions.find((s) => s.id === id) ?? null,
  };
}

const PREPARED_LEAD_RE = /^(?:prepared\s+for\s+you\s*:\s*)+/i;

/** Strip empty or noisy "Prepared for you:" prefixes so no card ever shows a blank stub title. */
export function stripPreparedLead(raw?: string | null): string {
  const s = (raw ?? "").replace(/\s+/g, " ").trim();
  if (!s) return "";
  return s.replace(PREPARED_LEAD_RE, "").trim();
}

/** True when a PreparedItem has no usable title, draft, options, jobs, todos, or content (a dead shell). */
export function isEmptyPreparedShell(i: PreparedItem): boolean {
  const happenedSubject = stripPreparedLead((i as { happened?: { subject?: string | null } }).happened?.subject);
  const hasTitle = Boolean(
    stripPreparedLead(i.subject) ||
      stripPreparedLead(i.summary) ||
      stripPreparedLead(i.ask) ||
      happenedSubject,
  );
  const hasDraft = Boolean((i.body ?? "").trim() || (i.options ?? []).some((o) => (o.reply ?? "").trim() || (o.label ?? "").trim()));
  const hasWork = Boolean(
    (i.jobs ?? []).length > 0 ||
      (i.todos ?? []).some((t) => (t.what ?? "").trim()) ||
      (i.prepared_writes ?? []).length > 0 ||
      (i.prepared_documents ?? []).length > 0,
  );
  const hasContext = Boolean(
    (i.message ?? "").trim() ||
      (i.facts ?? []).some((f) => f.trim()),
  );
  return !hasTitle && !hasDraft && !hasWork && !hasContext;
}

/** True when a HomeNeedItem has no usable title, line, quote, ask, draft, facts, or links. */
export function isEmptyNeedShell(i: HomeNeedItem): boolean {
  const cleanTitle = stripPreparedLead(i.title);
  const rawLine = (i.line ?? "").trim();
  const cleanLine = rawLine === "Only you can see this." ? "" : stripPreparedLead(rawLine);
  const hasContent = Boolean(
    cleanTitle ||
      cleanLine ||
      stripPreparedLead(i.ask) ||
      stripPreparedLead(i.quote) ||
      (i.body ?? "").trim() ||
      i.draft_ready ||
      (i.facts ?? []).some((f) => f.trim()) ||
      (i.links ?? []).length > 0,
  );
  return !hasContent;
}

/** A job's title as a person would say it: strips internal bracketed prompt instructions and keeps the full sentence without truncating mid-word. */
export const jobTitle = (t: string, job?: Pick<AssistJob, "summary" | "pieces">) => {
  const cleaned = stripPreparedLead(
    (t ?? "")
      .replace(/^\s*do\s+it:\s*/i, "")
      .replace(/\s*\[(?:Systems scope:|Tone:|Prepare all required|cross-system writes)[\s\S]*?\]\s*/gi, " ")
      .replace(/\s*\[[^[\]]*(?:Prepare all required|Systems scope|Tone:|cross-system writes|ready for approval)[^[\]]*\]\s*$/gi, "")
      .replace(/\s+/g, " ")
      .trim(),
  );
  const fallback =
    stripPreparedLead(job?.summary) ||
    stripPreparedLead(job?.pieces?.find((p) => stripPreparedLead(p.title))?.title) ||
    "Assist job";
  const base = cleaned || fallback;
  const s = base.split(/(?<=[.!?])\s|,\s(?=saying|with|and then)/)[0] ?? base;
  return s.trim();
};

/** A message's title when it has no subject: its first line that says something, never "Prepared for you: " and never cut off mid-word. */
const uuidy = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-/i;
export const itemTitle = (i: PreparedItem) => {
  const t = itemTitleFull(i);
  if (!uuidy.test(t)) return t;
  const rest = t.replace(/[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/gi, "").replace(/\b(request\s*id|id)\s*:?\s*$/i, "").trim();
  return rest.length > 12 ? rest : `Request from ${formatPersonName(i.sender) || "sender"}`;
};
const itemTitleFull = (i: PreparedItem) => {
  const subject = stripPreparedLead(i.subject);
  const ask = stripPreparedLead(i.ask);
  const summary = stripPreparedLead(i.summary);
  const firstTodo = stripPreparedLead(i.todos?.find((t) => stripPreparedLead(t.what))?.what);
  const happenedSubject = stripPreparedLead((i as { happened?: { subject?: string | null } }).happened?.subject);
  const firstMsgLine = (i.message ?? "")
    .split("\n")
    .map((l) => stripPreparedLead(l))
    .find((l) => l && !/^(hi|hello|hey|thanks|thank you)\b/i.test(l)) ?? "";
  const firstFact = stripPreparedLead(i.facts?.find((f) => stripPreparedLead(f)));
  const sender = formatPersonName(i.sender);
  return (
    (subject && !uuidy.test(subject) ? subject : "") ||
    (summary && !uuidy.test(summary) && i.kind === "todo" ? summary : "") ||
    ask ||
    (summary && !uuidy.test(summary) ? summary : "") ||
    firstTodo ||
    (happenedSubject && !uuidy.test(happenedSubject) ? happenedSubject : "") ||
    firstMsgLine ||
    firstFact ||
    (sender ? `Message from ${sender}` : "Action item")
  );
};
export const readyCount = (j: AssistJob) => j.pieces.filter((p) => p.status === "prepared" && !p.decision).length;

/** Who is signed in: reads from AuthProvider (zero duplicate /api/me fetches, hydration-safe). */
export function useMe() {
  const { state } = useAuth();
  const [hydrated, setHydrated] = useState(false);
  useEffect(() => {
    setHydrated(true);
  }, []);
  const data = hydrated && state.status === "signed-in" ? state.me : null;
  return useMemo(() => {
    const name = data?.display_name?.trim() || data?.email?.split("@")[0] || "";
    const nice = name.includes("@") ? name.split("@")[0] : name;
    const first = nice.split(/\s+/)[0] ?? "";
    const initials = nice.split(/\s+/).filter(Boolean).map((w) => w[0]).join("").slice(0, 2).toUpperCase();
    const extra = data as { can_read_finance?: boolean; full_read?: boolean } | null;
    return {
      name: nice ? nice[0].toUpperCase() + nice.slice(1) : "",
      first: first ? first[0].toUpperCase() + first.slice(1) : "",
      initials,
      email: data?.email ?? "",
      who: data?.principal ?? data?.email ?? "",
      roles: data?.roles ?? [],
      owner: !!data?.owner,
      accessLabel: data?.access_label ?? null,
      teamLeader: !!data?.team_leader,
      canReadFinance: !!extra?.can_read_finance,
      fullRead: !!extra?.full_read,
      loaded: !!data,
    };
  }, [data]);
}
