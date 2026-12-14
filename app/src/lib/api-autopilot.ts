import {
  call,
  getFresh,
  getFreshRead,
  getJson,
  getPaneRead,
  getRead,
  getSessionFresh,
  getSessionFreshRead,
  getWritesSent,
  readKey,
  registerApiCacheHooks,
  setHomeItemState,
  shouldSkipPrefetch,
  warmFreshJson,
} from "./api-core";
import { invalidateAssistCaches } from "./api-assist";
import type {
  ActionConfirm,
  ActionPreview,
  ActionRequest,
  ActionResult,
  ActionsLog,
  ActionStates,
  ApprovalsQueue,
  AutopilotArea,
  AutopilotAudit,
  AutopilotCatalog,
  AutopilotDecisionRequest,
  AutopilotDraftKept,
  AutopilotItem,
  AutopilotMode,
  AutopilotReplay,
  AutopilotSchedules,
  AutopilotScorecard,
  AutopilotSwitches,
  AutopilotWorkflowDetail,
  AutopilotWorkflowDraft,
  CardEvidence,
  DocFillRequest,
  EmailDraftPrepared,
  EmailDraftRequest,
  EntryConfirm,
  EntryHold,
  InstructFill,
  PreparedWrite,
  ReplyTriage,
  Suggestions,
  UploadPreview,
  ViewAsPeople,
  WorkLogKind,
  WorkLogOrganise,
  WorkLogPage,
  WorkLogSave,
  WorkLogThread,
  WriteApprove,
  WriteExecute,
  WriteIntentList,
  WriteIntentView,
  WritePreview,
} from "./types";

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


// Your own "needs my reply" list: only your mailbox and one-to-one chats; drafts are sent
// only through a card's preview and your confirm.
export function getReplies(signal?: AbortSignal): Promise<ReplyTriage> {
  return getRead<ReplyTriage>("/api/replies", signal);
}

/** The autopilot area: prepared items you may see, per workflow scores, state and switches. */
export function getAutopilot(signal?: AbortSignal, ahead = false): Promise<AutopilotArea> {
  ensureAutopilotHooks();
  const key = readKey("/api/autopilot");
  const last = autopilotLast;
  if (last && last.key === key && Date.now() - last.at < AUTOPILOT_REUSE_MS) return Promise.resolve(last.area);
  const before = getWritesSent();
  const read = getFresh<AutopilotArea>("/api/autopilot", AUTOPILOT_REUSE_MS, signal, ahead);
  // an answer read across a write is not kept
  read.then((area) => void (getWritesSent() === before && (autopilotLast = { key, at: Date.now(), area })), () => undefined);
  return read;
}

// Home asks for the autopilot area twice within a second or two (the needs-me panel, then the
// prepared list once your work is in; each 1-2 s on a busy server): a second ask this soon
// gets the first answer. Any write (and a sign-out) drops it, so a decision is never stale.
export const AUTOPILOT_REUSE_MS = 10_000;
let autopilotLast: { key: string; at: number; area: AutopilotArea } | null = null;
let autopilotHooksRegistered = false;
function ensureAutopilotHooks(): void {
  if (autopilotHooksRegistered) return;
  autopilotHooksRegistered = true;
  registerApiCacheHooks({
    onWrite: () => { autopilotLast = null; },
    onSessionReset: () => { autopilotLast = null; },
  });
}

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


export function getApprovals(signal?: AbortSignal): Promise<ApprovalsQueue> {
  return getSessionFreshRead<ApprovalsQueue>("/api/approvals", 30_000, signal);
}


/** Your confirmed actions, newest first. */
export function getActionsLog(signal?: AbortSignal, ahead = false): Promise<ActionsLog> {
  return getFresh<ActionsLog>("/api/actions/log", 20_000, signal, ahead);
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


/** Name, pin, attach to a case or close one of your threads. */
export async function organiseWorkThread(thread: string, body: WorkLogOrganise): Promise<WorkLogThread> {
  return (await (await call(threadPath(thread), { method: "POST", json: body })).json()) as WorkLogThread;
}

/** A Save or Unsave, kept in your work log as well as this browser. */
export async function logSaved(body: WorkLogSave): Promise<void> {
  await call("/api/work-log/saved", { method: "POST", json: body });
}
