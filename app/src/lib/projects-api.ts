// Typed client for /api/projects: Mission Control projects and Planner plans as their systems
// count them, a person's own Workbench items, and the Workbench layer (ball, comments, emails,
// Assist job). Same auth headers (Entra Bearer or cookie session) and view-as guard as api.ts.

import { ownerStreamHeaders } from "./api";
import { ApiError, apiErrorFrom } from "./errors";
import { VIEW_AS_HEADER, viewingAs } from "./view-as";

export type ProjectScope = "company" | "cross_team" | "team_pool" | "personal";
export type ProjectScopeFilter = "all" | ProjectScope;
export type ProjectStage = "scoping" | "active" | "waiting" | "blocked" | "ready_to_ship" | "done";
export type ProjectPriority = "high" | "normal" | "low";
export type ProjectSource = "mc" | "planner" | "user";
export type LeaseStatus = "none" | "queued" | "running" | "stopping" | "stopped" | "finished" | "failed" | "missing";
export type NegotiationCurrency = "USD" | "CAD";
export type ProjectPoolStatus = "unclaimed" | "claimed";

export interface ProjectLinkedRecord {
  handle: string;
  object_type: string;
  object_id: string;
  label: string;
  system: string;
  open_url: string;
}

export interface AgentLease {
  status: LeaseStatus;
  job_id: string | null;
  objective: string;
  by: string;
  at: string | null;
  progress: string;
  summary: string;
  note: string;
  mine: boolean;
  inspect_url: string | null;
}

export interface ProjectHandoffEntry {
  at: string;
  actor: string;
  from_owner: string;
  to_owner: string;
  note: string;
}

export interface ProjectNegotiation {
  counterparty: string;
  last_offer: number | null;
  target_value: number | null;
  currency: NegotiationCurrency | null;
  expires_at: string | null;
}

export interface ProjectCommentEntry {
  id: string;
  at: string;
  author: string;
  body: string;
  mentions: string[];
}

export interface ProjectThread {
  handle: string;
  subject: string;
  added_by: string;
  at: string | null;
  mine: boolean;
}

export interface ProjectMeasure {
  total: number;
  done: number;
  open: number;
  cancelled: number;
  unknown_state: number;
  progress_pct: number | null;
  overdue: number;
  oldest_overdue_days: number | null;
  gates_pending: number;
  gated_tasks: number;
  closed_7d: number;
  opened_7d: number | null;
}

export interface ProjectBlocker {
  kind: "overdue" | "gate";
  count: number;
  oldest_days: number | null;
  label: string;
}

export interface ProjectItem {
  id: string;
  title: string;
  source: ProjectSource;
  scope: ProjectScope;
  stage: ProjectStage;
  priority: ProjectPriority;
  pool_status: ProjectPoolStatus;
  owner: string;
  collaborators: string[];
  ball_in_court: string;
  ball_mine: boolean;
  passed_to_me: boolean;
  mine: boolean;
  waiting_on: string;
  progress_pct: number | null;
  measure: ProjectMeasure | null;
  measure_note: string;
  blockers: ProjectBlocker[];
  last_activity: string | null;
  open_url: string | null;
  open_label: string;
  health: string | null;
  value_usd: number | null;
  value_cad: number | null;
  due_date: string | null;
  linked_records: ProjectLinkedRecord[];
  threads: ProjectThread[];
  notes: string;
  workbench_notes: string;
  agent_lease: AgentLease;
  handoff_log: ProjectHandoffEntry[];
  negotiation: ProjectNegotiation | null;
  comments: ProjectCommentEntry[];
  updated_at: string;
}

export interface ProjectScopeCounts {
  all: number;
  company: number;
  cross_team: number;
  team_pool: number;
  personal: number;
  unclaimed_pool: number;
}

export interface ProjectPersonLoad {
  name: string;
  open: number;
  overdue: number;
  closed_7d: number;
  late_in: { project: string; count: number }[];
}

export interface RecurringSeries {
  title: string;
  cadence: string;
  occurrences: number;
  last_done: string | null;
  next_due: string | null;
  behind: number;
  people: string[];
  open_url: string | null;
}

export interface ProjectRecurringSeries extends RecurringSeries {
  project: string;
  project_id: string;
}

export interface ProjectRoadmapSummary {
  projects: number;
  active_projects: number;
  blocked: number;
  passed_to_me: number;
  with_agent_job: number;
  tasks_open: number;
  tasks_closed_7d: number;
  tasks_opened_7d: number | null;
  tasks_opened_7d_note: string;
  overdue_by_age: { under_7d: number; d7_30: number; over_30d: number };
  gates_pending: number;
  people: ProjectPersonLoad[];
  recurring: ProjectRecurringSeries[];
}

export interface ProjectSourcePart {
  source: "mc" | "planner";
  status: "ok" | "failed" | "off";
  note: string;
  projects: number;
  tasks: number;
  unplaced_tasks: number;
}

export interface ProjectRoadmapResponse {
  items: ProjectItem[];
  counts: ProjectScopeCounts;
  source_counts: Partial<Record<ProjectSource, number>>;
  summary: ProjectRoadmapSummary;
  parts: ProjectSourcePart[];
  as_of: string;
}

export interface ProjectTask {
  id: string;
  title: string;
  state: string;
  open: boolean;
  assignee: string | null;
  due: string | null;
  overdue: boolean;
  completed_at: string | null;
  gates_pending: number;
  bucket: string | null;
  open_url: string | null;
}

export interface ProjectDetail {
  project: ProjectItem;
  open_tasks: ProjectTask[];
  done_7d: ProjectTask[];
  recurring: RecurringSeries[];
}

export interface ProjectPerson {
  name: string;
  email: string;
  /** Where the company's RACI matrix has them doing (R) and deciding (A), by area. */
  raci?: string | null;
}

export interface ProjectLedgerRow {
  project_id: string;
  project_title: string;
  source: ProjectSource;
  status: LeaseStatus;
  by: string;
  at: string | null;
  objective: string;
  progress: string;
  note: string;
  mine: boolean;
  inspect_url: string | null;
}

export interface ProjectCreatePayload {
  title: string;
  scope?: ProjectScope;
  stage?: ProjectStage;
  priority?: ProjectPriority;
  owner?: string;
  collaborators?: string[];
  waiting_on?: string;
  value_usd?: number | null;
  value_cad?: number | null;
  due_date?: string | null;
  notes?: string;
  negotiation?: ProjectNegotiation | null;
}

export interface ProjectPatchPayload {
  stage?: ProjectStage;
  priority?: ProjectPriority;
  owner?: string;
  collaborators?: string[];
  waiting_on?: string;
  notes?: string;
  negotiation?: ProjectNegotiation | null;
}

export interface ProjectsQuery {
  scope?: ProjectScopeFilter;
  stage?: ProjectStage | "";
  source?: ProjectSource | "";
  q?: string;
}

async function requestJson<T>(
  path: string,
  options: { method?: "GET" | "POST" | "PATCH"; body?: unknown; signal?: AbortSignal } = {},
): Promise<T> {
  const method = options.method ?? "GET";
  const va = viewingAs();
  const extra: Record<string, string> = { Accept: "application/json" };
  if (options.body !== undefined) {
    extra["Content-Type"] = "application/json";
  }
  if (va) {
    if (method !== "GET") {
      throw new ApiError(403, "view_as_refused");
    }
    extra[VIEW_AS_HEADER] = va.key;
  }
  const hdrs = await ownerStreamHeaders(extra);
  const res = await fetch(path, {
    method,
    headers: hdrs,
    credentials: "same-origin",
    signal: options.signal,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
  });
  if (!res.ok) {
    throw await apiErrorFrom(res);
  }
  return (await res.json()) as T;
}

const path = (id: string, tail = "") => `/api/projects/${encodeURIComponent(id)}${tail}`;

export function getProjects(query: ProjectsQuery = {}, signal?: AbortSignal): Promise<ProjectRoadmapResponse> {
  const params = new URLSearchParams();
  if (query.scope && query.scope !== "all") params.set("scope", query.scope);
  if (query.stage) params.set("stage", query.stage);
  if (query.source) params.set("source", query.source);
  if (query.q && query.q.trim()) params.set("q", query.q.trim());
  const qs = params.toString();
  return requestJson<ProjectRoadmapResponse>(qs ? `/api/projects?${qs}` : "/api/projects", { signal });
}

export function getProjectDetail(projectId: string, signal?: AbortSignal): Promise<ProjectDetail> {
  return requestJson<ProjectDetail>(path(projectId), { signal });
}

export function getProjectPeople(signal?: AbortSignal): Promise<{ people: ProjectPerson[] }> {
  return requestJson<{ people: ProjectPerson[] }>("/api/projects/people", { signal });
}

export function getProjectLedger(signal?: AbortSignal): Promise<{ jobs: ProjectLedgerRow[] }> {
  return requestJson<{ jobs: ProjectLedgerRow[] }>("/api/projects/ledger", { signal });
}

export function createProject(payload: ProjectCreatePayload): Promise<ProjectItem> {
  return requestJson<ProjectItem>("/api/projects", { method: "POST", body: payload });
}

export function patchProject(projectId: string, payload: ProjectPatchPayload): Promise<ProjectItem> {
  return requestJson<ProjectItem>(path(projectId), { method: "PATCH", body: payload });
}

export function handoffProject(projectId: string, payload: { to_email: string; note?: string }): Promise<ProjectItem> {
  return requestJson<ProjectItem>(path(projectId, "/handoff"), { method: "POST", body: payload });
}

export function takeUpProject(projectId: string): Promise<ProjectItem> {
  return requestJson<ProjectItem>(path(projectId, "/take-up"), { method: "POST", body: {} });
}

export function claimProject(projectId: string, payload: { unclaim?: boolean; note?: string } = {}): Promise<ProjectItem> {
  return requestJson<ProjectItem>(path(projectId, "/claim"), { method: "POST", body: payload });
}

export function addProjectComment(projectId: string, payload: { body: string; mentions?: string[] }): Promise<ProjectItem> {
  return requestJson<ProjectItem>(path(projectId, "/comments"), { method: "POST", body: payload });
}

export function linkProjectThread(
  projectId: string,
  payload: { handle: string; subject?: string; unlink?: boolean },
): Promise<ProjectItem> {
  return requestJson<ProjectItem>(path(projectId, "/threads"), { method: "POST", body: payload });
}

/** Hand the project to Assist. Only after the person confirmed: a job runs the model at a cost. */
export function leaseProjectToAgent(projectId: string, payload: { objective?: string; confirmed: true }): Promise<ProjectItem> {
  return requestJson<ProjectItem>(path(projectId, "/lease-agent"), { method: "POST", body: payload });
}
