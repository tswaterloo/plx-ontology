import {
  call,
  clearCachedPaths,
  getFresh,
  getFreshRead,
  getJson,
  getPaneRead,
  getSessionFresh,
  getSessionFreshRead,
  readGeneration,
  readKey,
  shared,
  writeSessionFresh,
} from "./api-core";
import type { OpsAlarms } from "./api-admin";
import type { AssistJob, AssistJobs, AssistWorkflows } from "./api-assist";
import type { DraftList } from "./api-autopilot";
import type {
  ActionStates,
  AutopilotDecisionRequest,
  AutopilotItem,
  CurrencyAuditResponse,
  PreparedWrite,
  Suggestions,
  UpcomingMeetings,
  WorkLogSave,
} from "./types";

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
  clearCachedPaths(ASSIST_CACHE_PATHS);
}

/** Calendar events in the next 14 days, each with its brief link. Pass `summary=true` on Home for the slimmed payload. */
export function getUpcomingMeetings(signal?: AbortSignal, summary = false): Promise<UpcomingMeetings> {
  return getSessionFreshRead<UpcomingMeetings>(summary ? "/api/brief/meetings?summary=1" : "/api/brief/meetings", 60_000, signal);
}

export function getOpsAlarms(signal?: AbortSignal, ahead = false): Promise<OpsAlarms> {
  const before = readGeneration();
  const read = shared(`json ${readKey("/api/ops/status")}`, (s) => getJson<OpsAlarms>("/api/ops/status", s, ahead), signal);
  read.then((got) => {
    if (readGeneration() === before) writeSessionFresh("/api/ops/status", got);
  }, () => undefined);
  return read;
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

export function getAssistJobs(signal?: AbortSignal, fresh = false): Promise<AssistJobs> {
  if (fresh) return getJson<AssistJobs>("/api/assist/jobs", signal);
  return getSessionFresh<AssistJobs>("/api/assist/jobs", 30_000, signal);
}

export function getAssistWorkflows(signal?: AbortSignal): Promise<AssistWorkflows> {
  return getSessionFresh<AssistWorkflows>("/api/assist/workflows", 30_000, signal);
}

export async function requestAssistJob(text: string, fromItem?: string | null): Promise<AssistJob> {
  const res = (await (await call("/api/assist/jobs", {
    method: "POST",
    json: { text, confirmed: true, ...(fromItem ? { from_item: fromItem } : {}) },
  })).json()) as AssistJob;
  invalidateAssistCaches();
  return res;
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

export async function prepareAssistChange(jobId: string, n: number, index: number): Promise<PreparedWrite> {
  const res = (await (await call(`/api/assist/jobs/${encodeURIComponent(jobId)}/pieces/${n}/changes/${index}/prepare`, { method: "POST" })).json()) as PreparedWrite;
  invalidateAssistCaches();
  return res;
}

export async function getAutopilotDrafts(signal?: AbortSignal, allAges = false, ahead = false): Promise<DraftList> {
  return getFresh<DraftList>(allAges ? "/api/autopilot/drafts?all_ages=true" : "/api/autopilot/drafts", 30_000, signal, ahead);
}

export function getSuggestions(signal?: AbortSignal, ahead = false): Promise<Suggestions> {
  return getFreshRead<Suggestions>("/api/suggestions", 30_000, signal, ahead);
}

export function getActionStates(signal?: AbortSignal): Promise<ActionStates> {
  return getPaneRead<ActionStates>("/api/actions/state", signal);
}

export async function decideAutopilotItem(itemId: string, body: AutopilotDecisionRequest): Promise<AutopilotItem> {
  const res = (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/decision`, { method: "POST", json: body })).json()) as AutopilotItem;
  invalidateAssistCaches();
  return res;
}

export async function requestDraft(itemId: string): Promise<{ status: "working" }> {
  return (await (await call(`/api/autopilot/items/${encodeURIComponent(itemId)}/draft`, { method: "POST" })).json()) as { status: "working" };
}

export function getPrepared(preparedId: string, signal?: AbortSignal): Promise<PreparedWrite> {
  return getJson<PreparedWrite>(`/api/prepared/${encodeURIComponent(preparedId)}`, signal);
}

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

export async function logSaved(body: WorkLogSave): Promise<void> {
  await call("/api/work-log/saved", { method: "POST", json: body });
}
