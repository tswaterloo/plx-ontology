import { ApiError } from "./errors";
import {
  call,
  getFresh,
  getJson,
  getSessionFresh,
  getSessionFreshRead,
  getShared,
  readGeneration,
  readKey,
  shared,
  writeSessionFresh,
} from "./api-core";
import type {
  Brief,
  CurrencyAuditResponse,
  FeedbackEntry,
  FeedbackList,
  FeedbackRequest,
  FeedbackResponse,
  FeedbackStatus,
  ItemFeedbackRequest,
  LabourPage,
  NotebookList,
  NotebookNote,
  MeetingFollowUpResponse,
  MyActionItemsResponse,
  NoteFeedbackRequest,
  TeamPersonDetail,
  TeamView,
  TimeSaved,
  TrustPage,
  UpcomingMeetings,
  Workload,
  WorkloadGrants,
  WorkloadGrantSheet,
  WhoDoesWhat,
  WhoEditDone,
  WhoEditRequest,
} from "./types";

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
  /** The check's own short name (its label; a job's own description): the headline. */
  title?: string;
  /** What the check measured now, with its numbers. */
  now?: string;
  opened_at: string;
  last_seen_at?: string;
  closed_at?: string;
  level?: "info" | "warning" | "high" | "critical";
  paused?: { until: string; why: string };
  /** Already owned (deploy/ops/known-alarms.json): who has it, why, and the date it opens again if not closed. */
  known?: { owner: string; why: string; until: string; needs_action?: boolean; waiting_on?: string; ask?: string };
  /** One failing job's other incidents (its timer, a late output), grouped under this one (operating/ops_triage.py). */
  also?: { key: string; level?: string; line?: string; opened_at?: string }[];
  job?: { host: string; scope: string; unit: string };
  /** A quality score's subject (operating/ops_triage.py QUALITY_CHECKS). */
  measures?: string;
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
  /** Waiting on a named person for one exact ask, with dates (not counted as needing attention). */
  waiting?: OpsIncident[];
  /** Quality scores below their target (goals, not broken jobs; not counted as needing attention). */
  quality?: OpsIncident[];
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
  const before = readGeneration();
  const read = shared(`json ${readKey("/api/ops/status")}`, (s) => getJson<OpsAlarms>("/api/ops/status", s, ahead), signal);
  read.then((got) => {
    if (readGeneration() === before) writeSessionFresh("/api/ops/status", got);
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

/** The company's RACI matrix by area with the people in each role, its status, source, edits and open questions (leadership only). */
export function getWhoDoesWhat(signal?: AbortSignal): Promise<WhoDoesWhat> {
  return getJson<WhoDoesWhat>("/api/team/who-does-what", signal);
}

/** Keep one edit of the matrix under your name with its source (every edit is kept). */
export async function editWhoDoesWhat(body: WhoEditRequest): Promise<WhoEditDone> {
  return (await (await call("/api/team/who-does-what/edits", { method: "POST", json: body })).json()) as WhoEditDone;
}

export function teamPersonPath(key: string): string {
  return `/api/team/${encodeURIComponent(key)}`;
}

// One person's drill-down (404 for a person you may not open).
export function getTeamPerson(key: string, signal?: AbortSignal, ahead = false): Promise<TeamPersonDetail> {
  return getFresh<TeamPersonDetail>(teamPersonPath(key), 30_000, signal, ahead);
}


/** Calendar events in the next 14 days, each with its brief link. */
export function getUpcomingMeetings(signal?: AbortSignal): Promise<UpcomingMeetings> {
  return getSessionFreshRead<UpcomingMeetings>("/api/brief/meetings", 60_000, signal);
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

/** The data notebook as this reader may read it: every note, the server's rules decide each. */
export function getNotebook(signal?: AbortSignal): Promise<NotebookList> {
  return getJson<NotebookList>("/api/notebook", signal);
}

/** A note in plain words (the owner only): kept as a candidate with the reader as its writer. */
export async function addNote(text: string, readableByAll: boolean): Promise<NotebookNote> {
  return (await (await call("/api/notebook", { method: "POST", json: { text, readable_by_all: readableByAll } })).json()) as NotebookNote;
}

/** Whether a note holds; `counted` on the answer says whether the check moved it. */
export async function checkNote(id: string, holds: boolean, said?: string): Promise<NotebookNote> {
  return (await (await call(`/api/notebook/${encodeURIComponent(id)}/check`, { method: "POST", json: { holds, ...(said ? { said } : {}) } })).json()) as NotebookNote;
}

/** The Trust page: freshness, answer scores, alert precision, autopilot, switches. */
export function getTrust(signal?: AbortSignal): Promise<TrustPage> {
  const before = readGeneration();
  const read = getJson<TrustPage>("/api/trust", signal);
  read.then((got) => {
    if (readGeneration() === before) writeSessionFresh("/api/trust", got);
  }, () => undefined);
  return read;
}

export function getTimeSaved(everyone = false, signal?: AbortSignal): Promise<TimeSaved> {
  return getSessionFresh<TimeSaved>(`/api/time-saved${everyone ? "?everyone=true" : ""}`, 30_000, signal);
}
