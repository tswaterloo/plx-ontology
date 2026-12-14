import {
  call,
  clearCachedPaths,
  getFresh,
  getJson,
  getPaneRead,
  getSessionFresh,
} from "./api-core";
import type {
  CardEvidence,
  LearningHealthResponse,
  MemoryItem,
  MemoryItems,
  MemoryPeople,
  MemorySave,
  PreparedWrite,
} from "./types";

/** The same evidence for one piece of your own job (each source's who, when, exact line and link). */
export function getPieceEvidence(jobId: string, n: number, signal?: AbortSignal): Promise<CardEvidence> {
  return getFresh<CardEvidence>(
    `/api/assist/jobs/${encodeURIComponent(jobId)}/pieces/${n}/evidence`, 60_000, signal);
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
  clearCachedPaths(ASSIST_CACHE_PATHS);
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
