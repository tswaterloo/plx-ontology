import type { AssistJob } from "@/lib/api";
import type { Answer, EvidenceItem } from "@/lib/types";

export type DecisionBotMode = "decide" | "lease" | "relay";

export type RelayChannel = "outlook" | "teams";

export type DecisionOptionId = "A" | "B" | "C" | "D";

export const DECISION_OPTION_IDS: readonly DecisionOptionId[] = ["A", "B", "C", "D"];

export interface DecisionOption {
  id: DecisionOptionId;
  title: string;
  why: string;
  tradeoff: string;
  recommended: boolean;
  evidenceIds: string[];
}

export interface DecisionEvidence {
  id: string;
  system: string;
  kind: string;
  title: string;
  handle: string;
  openUrl: string | null;
  externalUrl: string | null;
  externalLabel: string | null;
  when: string | null;
  who: string | null;
  excerpt: string | null;
}

export interface DecisionBrief {
  verdict: string;
  options: DecisionOption[];
  recommendedId: DecisionOptionId;
  whyRecommended: string;
  evidence: DecisionEvidence[];
  sourcesChecked: string[];
  latencyMs: number | null;
  outcome: string;
  rawAnswer: string;
  conversationId: string | null;
}

export interface RelaySourceLink {
  label: string;
  url: string;
}

export interface RelayTeammate {
  id: string;
  name: string;
  email: string;
  role: string;
  department: string;
}

export interface RelayDraft {
  recipient: string;
  recipientEmail: string;
  channel: RelayChannel;
  subject: string;
  lines: [string, string];
  body: string;
  sources: RelaySourceLink[];
  outlookHref: string;
  mailtoHref: string;
  teamsHref: string;
  teamsCardMarkdown: string;
}

export type AssistJobStage = "queued" | "running" | "prepared" | "completed" | "failed" | "stopped";

export interface TrackedAssistJob {
  id: string;
  task: string;
  optionId?: DecisionOptionId | "OTHER";
  stage: AssistJobStage;
  message: string;
  progress: string;
  summary: string;
  startedAtMs: number;
  finishedAtMs?: number;
  at: string;
  assistHref: string;
  piecesPrepared: number;
}

export interface LeasePreset {
  id: string;
  label: string;
  task: string;
  category: string;
}

export interface LiveTraceStep {
  id: string;
  label: string;
  kind: "status" | "tool" | "sources" | "verdict";
  status: "active" | "done";
  elapsedMs?: number;
}

export type DecisionRouteArea = "purchasing" | "projects" | "insights" | "meetings" | "triage";

export interface RouteDecisionContext {
  area: DecisionRouteArea;
  label: string;
  chips: readonly string[];
}

export interface DecisionTurn {
  id: string;
  question: string;
  verdict: string;
  recommendedId: DecisionOptionId;
  recommendedTitle: string;
  conversationId: string | null;
  at: string;
}

export const MAX_DECISION_HISTORY = 3;

const ROUTE_CONTEXT_CATALOG: Record<DecisionRouteArea, RouteDecisionContext> = {
  purchasing: {
    area: "purchasing",
    label: "Purchasing",
    chips: [
      "Which overdue POs risk stopping production?",
      "Draft supplier escalation for top late PO",
      "Should we expedite open late POs or wait for supplier ETA?",
    ],
  },
  projects: {
    area: "projects",
    label: "Projects & Handoffs",
    chips: [
      "Which active project handoffs are blocked or overdue?",
      "What is the fastest path to unblock the top stalled project?",
      "Summarize project handoff risks needing sign-off today",
    ],
  },
  insights: {
    area: "insights",
    label: "Insights & Drivers",
    chips: [
      "What drove the biggest revenue and margin variance this month?",
      "Compare top revenue drivers CAD vs USD this month",
      "Which KPI shifted furthest from its period average?",
    ],
  },
  meetings: {
    area: "meetings",
    label: "Meetings",
    chips: [
      "What open action items from recent meetings are overdue?",
      "Brief me on decisions needed before the next weekly review",
      "Which customer or PO risks should be raised today?",
    ],
  },
  triage: {
    area: "triage",
    label: "Executive Triage",
    chips: [
      "What needs my decision first today across orders, AR, and Assist?",
      "Which overdue customer invoices need attention today?",
      "Should we expedite overdue POs or wait for supplier ETA?",
    ],
  },
};

/** Pure: auto-detect route-aware quick decision chips from pathname or explicit pageContext. */
export function resolveRouteDecisionContext(
  pathname?: string | null,
  pageContext?: string | null,
): RouteDecisionContext {
  const path = (pathname ?? "").trim().toLowerCase();
  const ctx = (pageContext ?? "").trim().toLowerCase();

  if (
    path.startsWith("/po") ||
    path.startsWith("/supplier") ||
    path.startsWith("/order") ||
    /\b(purchasing|purchase order|late po|supplier)\b/.test(ctx)
  ) {
    return ROUTE_CONTEXT_CATALOG.purchasing;
  }
  if (path.startsWith("/projects") || /\b(project|handoff|roadmap)\b/.test(ctx)) {
    return ROUTE_CONTEXT_CATALOG.projects;
  }
  if (path.startsWith("/insights") || /\b(insights|kpi|margin|variance|dashboard)\b/.test(ctx)) {
    return ROUTE_CONTEXT_CATALOG.insights;
  }
  if (path.startsWith("/meetings") || /\b(meeting|weekly review)\b/.test(ctx)) {
    return ROUTE_CONTEXT_CATALOG.meetings;
  }
  return ROUTE_CONTEXT_CATALOG.triage;
}

/** Pure: detect Cmd+Shift+D (macOS) or Ctrl+Shift+D (Windows/Linux) to jump directly into Decide mode. */
export function isDecideShortcut(e: {
  metaKey?: boolean;
  ctrlKey?: boolean;
  shiftKey?: boolean;
  altKey?: boolean;
  key?: string;
}): boolean {
  return Boolean(
    (e.metaKey || e.ctrlKey) &&
      e.shiftKey &&
      !e.altKey &&
      (e.key ?? "").toLowerCase() === "d",
  );
}

/** Pure: clean up a raw streaming status or tool step label into a compact activity chip label. */
export function normalizeLiveStepLabel(raw: string): string {
  const cleaned = raw.replace(/\s+/g, " ").trim();
  if (!cleaned) return "";
  return cleaned.length > 64 ? `${cleaned.slice(0, 61)}...` : cleaned;
}

/** Pure: append a live streaming activity step while marking prior active steps complete. */
export function pushLiveTraceStep(
  steps: readonly LiveTraceStep[],
  next: {
    label: string;
    kind: LiveTraceStep["kind"];
    elapsedMs?: number;
    status?: "active" | "done";
  },
): LiveTraceStep[] {
  const label = normalizeLiveStepLabel(next.label);
  if (!label) return [...steps];

  const desiredStatus = next.status ?? (next.kind === "sources" || next.kind === "verdict" ? "done" : "active");
  const last = steps[steps.length - 1];
  if (last && last.label.toLowerCase() === label.toLowerCase()) {
    const updated = [...steps];
    updated[updated.length - 1] = {
      ...last,
      status: desiredStatus,
      elapsedMs: next.elapsedMs ?? last.elapsedMs,
    };
    return updated;
  }

  const settled = steps.map((s) => (s.status === "active" ? { ...s, status: "done" as const } : s));
  const entry: LiveTraceStep = {
    id: `step-${settled.length}-${label.toLowerCase().replace(/[^a-z0-9]+/g, "-").slice(0, 24)}`,
    label,
    kind: next.kind,
    status: desiredStatus,
    elapsedMs: next.elapsedMs,
  };
  return [...settled, entry].slice(-6);
}

/** Pure: extract an immediate 1-line verdict from partial streaming text as tokens arrive. */
export function extractStreamingVerdict(rawText: string): { verdict: string; rest: string } {
  const trimmed = rawText.trim();
  if (!trimmed) return { verdict: "", rest: "" };

  const lines = trimmed
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);

  if (lines.length === 0) return { verdict: "", rest: "" };

  const first = lines[0];
  const strippedFirst = cleanLine(
    first.replace(/^(?:line\s*1\s*[-—:]\s*)?(?:\*\*)?(?:direct\s+)?(?:verdict|answer|bottom line|tl;dr|summary)\s*[:—-]\s*/i, ""),
  );

  if (lines.length === 1) {
    if (/^(?:option\s+)?[ABCD]\s*[:.)-]/i.test(first)) {
      return { verdict: "", rest: cleanLine(first) };
    }
    return { verdict: strippedFirst.slice(0, 240), rest: "" };
  }

  const restLines = lines.slice(1).map(cleanLine).filter(Boolean);
  return {
    verdict: strippedFirst.slice(0, 240),
    rest: restLines.join(" · ").slice(0, 320),
  };
}

/** Pure: append a completed turn to the rolling follow-up breadcrumb (capped at MAX_DECISION_HISTORY). */
export function appendDecisionTurn(
  history: readonly DecisionTurn[],
  turn: DecisionTurn,
): DecisionTurn[] {
  const filtered = history.filter((t) => t.id !== turn.id);
  return [...filtered, turn].slice(-MAX_DECISION_HISTORY);
}

/** Pure: generate snappy 1-click follow-up chips tailored to the current brief and route area. */
export function buildFollowUpSuggestions(
  brief: DecisionBrief,
  area: DecisionRouteArea,
): readonly string[] {
  const rec = brief.recommendedId;
  if (area === "purchasing") {
    return [
      "What if we split the shipment?",
      "Compare USD vs CAD impact",
      `What is the main risk with Option ${rec}?`,
    ];
  }
  if (area === "projects") {
    return [
      `Who owns the next handoff step for Option ${rec}?`,
      "Compare schedule impact of Option A vs B",
      "What blocks Option A from starting today?",
    ];
  }
  if (area === "insights") {
    return [
      "Compare USD vs CAD impact",
      "What drove the biggest outlier in this period?",
      `What if we exclude the top item from Option ${rec}?`,
    ];
  }
  return [
    "What if we split the shipment?",
    "Compare USD vs CAD impact",
    `What could go wrong with Option ${rec}?`,
  ];
}

export const LEASE_AGENT_PRESETS: readonly LeasePreset[] = [
  {
    id: "draft-quote",
    label: "Draft quote + margin check",
    task: "Draft a customer quote using the standard template and check USD/CAD landed margin before sending",
    category: "Sales",
  },
  {
    id: "chase-po-eta",
    label: "Chase overdue PO ETA",
    task: "Check open late purchase orders missing supplier ETA, draft follow-up emails for approval, and log status",
    category: "Purchasing",
  },
  {
    id: "reconcile-margin",
    label: "Reconcile quarterly margin",
    task: "Reconcile Q3 gross margin across BC invoices and PO costs with explicit USD/CAD currency breakdown",
    category: "Finance",
  },
  {
    id: "overdue-ar",
    label: "Follow up overdue invoice",
    task: "Review top overdue receivables, inspect payment emails and credit memos, and prepare polite collection drafts",
    category: "Finance",
  },
];

export const RELAY_RECIPIENT_PRESETS: readonly { id: string; label: string; role: string }[] = [
  { id: "ops", label: "Operations Lead", role: "Operations" },
  { id: "purchasing", label: "Purchasing Lead", role: "Purchasing" },
  { id: "finance", label: "Finance Lead", role: "Finance" },
  { id: "sales", label: "Sales Lead", role: "Sales" },
  { id: "exec", label: "Leadership", role: "Executive" },
];

const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const EMBEDDED_EMAIL_RE = /\(([^()\s@]+@[^()\s@]+\.[^()\s@]+)\)/;

/** Pure: 1-2 character avatar initials for a teammate name or email address. */
export function teammateInitials(nameOrEmail: string): string {
  const clean = nameOrEmail.trim();
  if (!clean) return "?";
  const base = clean.includes("@") ? clean.split("@")[0] : clean;
  const parts = base.split(/[\s._-]+/).filter(Boolean);
  if (parts.length >= 2) {
    return `${parts[0][0]}${parts[parts.length - 1][0]}`.toUpperCase();
  }
  return base.slice(0, 2).toUpperCase();
}

function formatRoleLabel(raw: string): string {
  return raw
    .trim()
    .replace(/_/g, " ")
    .replace(/\b\w/g, (ch) => ch.toUpperCase());
}

export interface RawColleagueLike {
  key?: string | null;
  name?: string | null;
  email?: string | null;
  role?: string | null;
  department?: string | null;
}

export interface RawTeamPersonLike {
  key?: string | null;
  name?: string | null;
  email?: string | null;
  team?: string | null;
  roles?: readonly string[] | null;
  shared?: boolean | null;
}

/**
 * Pure: normalize and deduplicate real teammates from `/api/autopilot/colleagues`
 * and `/api/team` into searchable Relay entries with real email addresses.
 */
export function normalizeRelayTeammates(
  colleagues?: readonly RawColleagueLike[] | null,
  teamPeople?: readonly RawTeamPersonLike[] | null,
): RelayTeammate[] {
  const byKey = new Map<string, RelayTeammate>();
  const keyByName = new Map<string, string>();

  const upsert = (entry: {
    id: string;
    rawName: string;
    rawEmail: string;
    role: string;
    department: string;
  }) => {
    let name = entry.rawName.trim();
    let email = entry.rawEmail.trim().toLowerCase();

    if (!email && name.includes("@") && !name.includes(" ")) {
      email = name.toLowerCase();
      name = email
        .split("@")[0]
        .replace(/[._-]+/g, " ")
        .replace(/\b\w/g, (ch) => ch.toUpperCase());
    } else if (!email) {
      const embedded = EMBEDDED_EMAIL_RE.exec(name);
      if (embedded) {
        email = embedded[1].trim().toLowerCase();
        name = name.replace(EMBEDDED_EMAIL_RE, "").trim() || email;
      }
    }

    if (!name && !email) return;
    if (!email && UUID_RE.test(name)) return;
    const displayName = name || email;
    const nameKey = displayName.toLowerCase();
    const primaryKey = email || `name:${nameKey}`;
    const existingKey = byKey.has(primaryKey) ? primaryKey : keyByName.get(nameKey);

    if (existingKey && byKey.has(existingKey)) {
      const prev = byKey.get(existingKey)!;
      const merged: RelayTeammate = {
        id: prev.id || entry.id || primaryKey,
        name: prev.name.includes("@") && !displayName.includes("@") ? displayName : prev.name,
        email: prev.email || email,
        role: prev.role || entry.role,
        department: prev.department || entry.department,
      };
      if (existingKey !== primaryKey && email && !prev.email) {
        byKey.delete(existingKey);
        byKey.set(primaryKey, merged);
        keyByName.set(merged.name.toLowerCase(), primaryKey);
      } else {
        byKey.set(existingKey, merged);
      }
      return;
    }

    const item: RelayTeammate = {
      id: entry.id || primaryKey,
      name: displayName,
      email,
      role: entry.role,
      department: entry.department,
    };
    byKey.set(primaryKey, item);
    if (!keyByName.has(nameKey)) keyByName.set(nameKey, primaryKey);
  };

  for (const c of colleagues ?? []) {
    if (!c) continue;
    upsert({
      id: String(c.key ?? "").trim(),
      rawName: String(c.name ?? ""),
      rawEmail: String(c.email ?? ""),
      role: c.role ? formatRoleLabel(String(c.role)) : "",
      department: c.department ? String(c.department).trim() : "",
    });
  }

  for (const p of teamPeople ?? []) {
    if (!p || p.shared) continue;
    const roles = (p.roles ?? []).filter(Boolean).map((r) => formatRoleLabel(String(r)));
    upsert({
      id: String(p.key ?? "").trim(),
      rawName: String(p.name ?? ""),
      rawEmail: String(p.email ?? ""),
      role: roles[0] ?? "",
      department: p.team ? String(p.team).trim() : "",
    });
  }

  return Array.from(byKey.values()).sort((a, b) => {
    const aHas = a.email ? 0 : 1;
    const bHas = b.email ? 0 : 1;
    if (aHas !== bHas) return aHas - bHas;
    return a.name.localeCompare(b.name);
  });
}

/** Pure: case-insensitive filter across teammate name, email, role, and department. */
export function filterRelayTeammates(
  teammates: readonly RelayTeammate[],
  query: string,
): RelayTeammate[] {
  const q = query.trim().toLowerCase();
  if (!q) return [...teammates];
  return teammates.filter(
    (t) =>
      t.name.toLowerCase().includes(q) ||
      t.email.toLowerCase().includes(q) ||
      t.role.toLowerCase().includes(q) ||
      t.department.toLowerCase().includes(q),
  );
}

/** Pure: format a concise 1-line dual-currency YTD audit snippet for Relay drafts. */
export function formatCurrencyAuditRelayLine(audit: {
  year: number;
  ytd: {
    usd_amount: number;
    cad_amount: number;
    functional_cad: number;
    exchange_rate_applied?: number | null;
  };
}): string {
  const fmt = (n: number) =>
    `$${Math.abs(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  const sign = (n: number) => (n < 0 ? `-${fmt(n)}` : fmt(n));
  const fx =
    audit.ytd.exchange_rate_applied && audit.ytd.exchange_rate_applied > 0
      ? ` (FX ${audit.ytd.exchange_rate_applied.toFixed(4)})`
      : "";
  return `${audit.year} YTD Sales: USD ${sign(audit.ytd.usd_amount)} | CAD ${sign(audit.ytd.cad_amount)} | Functional CAD ${sign(audit.ytd.functional_cad)}${fx}.`;
}

/**
 * Concise Grok-style framing sent to the Ask engine so responses come back punchy,
 * option-oriented (A/B/C/D + Other), and backed by exact records, emails, and files.
 */
export function buildDecidePrompt(
  question: string,
  pageContext?: string | null,
  priorTurns?: readonly DecisionTurn[],
): string {
  const cleanQ = question.trim();
  const ctx = pageContext?.trim();
  const recent = (priorTurns ?? []).slice(-MAX_DECISION_HISTORY);
  const historyBlock =
    recent.length > 0
      ? [
          "Prior decision context (follow-up turn — build directly on these earlier verdicts):",
          ...recent.map(
            (t, idx) =>
              `Turn ${idx + 1} Q: ${t.question} | Verdict: ${t.verdict} | Rec ${t.recommendedId}: ${t.recommendedTitle}`,
          ),
        ].join("\n")
      : "";

  const parts = [
    "Respond as a terse executive decision brief (zero filler, no preamble):",
    "Line 1 - Verdict: one direct sentence answering the question with exact figures and currencies (USD, CAD, and functional currency when applicable).",
    "Option A: <concrete action> | Why: <why this works> | Risk: <key risk or tradeoff>",
    "Option B: <alternative action> | Why: <why this works> | Risk: <key risk or tradeoff>",
    "Option C: <staged or lower-cost action> | Why: <why this works> | Risk: <key risk or tradeoff>",
    "Option D: <hold, escalate, or defer action> | Why: <why this works> | Risk: <key risk or tradeoff>",
    "Why I recommend A: <1-2 crisp sentences citing exact records, emails, files, dates, and currency basis>. (The user may also enter Other / Custom.)",
    ctx ? `Active context: ${ctx}` : "",
    historyBlock,
    recent.length > 0 ? `Follow-up question: ${cleanQ}` : `Question: ${cleanQ}`,
  ].filter(Boolean);
  return parts.join("\n");
}

/**
 * Frame a crisp 2-line relay draft request for Outlook or Teams (preview only, never auto-sent).
 */
export function buildRelayPrompt(topic: string, recipient: string, channel: RelayChannel): string {
  const cleanTopic = topic.trim();
  const cleanRecipient = recipient.trim() || "the team";
  const channelName = channel === "teams" ? "Microsoft Teams" : "Outlook email";
  return [
    `Draft a crisp 2-line ${channelName} update for ${cleanRecipient} grounded in Workbench records.`,
    "Line 1: Exact current status and numbers (keep currency labels intact).",
    "Line 2: Clear next step or decision needed.",
    "No greetings, no filler, maximum 2 lines. Preview only; do not send.",
    `Topic: ${cleanTopic}`,
  ].join("\n");
}

function cleanLine(raw: string): string {
  return raw
    .replace(/^[-*•]\s*/, "")
    .replace(/\*\*/g, "")
    .replace(/`/g, "")
    .replace(/\s+/g, " ")
    .trim();
}

interface ParsedOptionFields {
  title: string;
  why: string;
  tradeoff: string;
}

function splitOptionFields(raw: string): ParsedOptionFields {
  const cleaned = cleanLine(raw);

  // Split pipe-delimited segments: "<title> | Why: <why> | Risk/Tradeoff: <risk>"
  if (cleaned.includes("|")) {
    const parts = cleaned.split(/\s*\|\s*/).map((p) => p.trim()).filter(Boolean);
    const title = parts[0] ?? cleaned;
    let why = "";
    let tradeoff = "";
    for (const seg of parts.slice(1)) {
      const whyMatch = /^(?:why(?:\s+recommended)?|upside|benefit|rationale)\s*[:—-]\s*(.+)$/i.exec(seg);
      if (whyMatch) {
        why = whyMatch[1].trim();
        continue;
      }
      const riskMatch = /^(?:key\s+risk|risk\s*\/\s*tradeoff|tradeoff|risk|cost|con|downside|note)\s*[:—-]\s*(.+)$/i.exec(seg);
      if (riskMatch) {
        tradeoff = riskMatch[1].trim();
        continue;
      }
      if (!why) why = seg;
      else if (!tradeoff) tradeoff = seg;
    }
    return {
      title,
      why,
      tradeoff: tradeoff || "Review linked source records before committing.",
    };
  }

  // Legacy em-dash / dash format: "<title> — Tradeoff: <tradeoff>"
  const sep = /\s+(?:—|--|-)\s*(?:key\s+risk|risk\s*\/\s*tradeoff|tradeoff|risk|cost|con|note)\s*:\s*/i.exec(cleaned);
  if (sep && sep.index !== undefined) {
    return {
      title: cleaned.slice(0, sep.index).trim(),
      why: "",
      tradeoff: cleaned.slice(sep.index + sep[0].length).trim(),
    };
  }
  const dash = /\s+[—–]\s+/.exec(cleaned);
  if (dash && dash.index !== undefined) {
    return {
      title: cleaned.slice(0, dash.index).trim(),
      why: "",
      tradeoff: cleaned.slice(dash.index + dash[0].length).trim(),
    };
  }
  const paren = /^(.+?)\s*\(([^()]{8,140})\)\s*$/.exec(cleaned);
  if (paren) {
    return {
      title: paren[1].trim(),
      why: "",
      tradeoff: paren[2].trim(),
    };
  }
  return {
    title: cleaned,
    why: "",
    tradeoff: "Review linked source records before committing.",
  };
}

function safeHref(url?: string | null): string | null {
  if (!url) return null;
  const trimmed = url.trim();
  if (!trimmed) return null;
  if (trimmed.startsWith("/") || /^https?:\/\//i.test(trimmed)) return trimmed;
  return null;
}

/** Extract normalized, clickable Chain-of-Custody evidence from an Ask Answer payload. */
export function extractDecisionEvidence(answer: Answer): DecisionEvidence[] {
  const out: DecisionEvidence[] = [];
  const seen = new Set<string>();

  const pushItem = (ev: DecisionEvidence) => {
    const key = `${ev.system}::${ev.handle || ev.title}`.toLowerCase();
    if (seen.has(key)) return;
    seen.add(key);
    out.push(ev);
  };

  for (const item of (answer.evidence ?? []) as EvidenceItem[]) {
    pushItem({
      id: `ev-${out.length}`,
      system: item.system || "Record",
      kind: item.kind || "Source",
      title: item.title || item.handle,
      handle: item.handle,
      openUrl: safeHref(item.open_url) ?? (item.handle ? `/source?handle=${encodeURIComponent(item.handle)}` : null),
      externalUrl: safeHref(item.external_url),
      externalLabel: item.external_label ?? null,
      when: item.when ?? null,
      who: item.who ?? null,
      excerpt: item.excerpt ?? null,
    });
  }

  for (const fact of answer.facts ?? []) {
    for (const src of fact.sources ?? []) {
      pushItem({
        id: `fact-${out.length}`,
        system: src.system || "ERP",
        kind: src.label || "Fact",
        title: src.label || fact.text.slice(0, 72),
        handle: src.handle,
        openUrl: safeHref(src.open_url) ?? (src.handle ? `/source?handle=${encodeURIComponent(src.handle)}` : null),
        externalUrl: null,
        externalLabel: null,
        when: src.as_of ?? null,
        who: null,
        excerpt: src.quote ?? fact.text.slice(0, 140),
      });
    }
  }

  for (const cited of answer.cited ?? []) {
    const title = cited.measure?.name || cited.about || "Queried table";
    const viewName = cited.work?.views?.[0] || title;
    pushItem({
      id: `cited-${out.length}`,
      system: "SQL",
      kind: `${cited.rows?.length ?? 0} rows`,
      title,
      handle: viewName,
      openUrl: `/ask?find=${encodeURIComponent(title)}`,
      externalUrl: null,
      externalLabel: null,
      when: cited.as_of ?? null,
      who: null,
      excerpt: cited.about ?? null,
    });
  }

  return out.slice(0, 8);
}

/** Collect glass-box trace items showing what systems, tables, and checks produced the brief. */
export function extractSourcesChecked(answer: Answer, evidence: readonly DecisionEvidence[]): string[] {
  const checked: string[] = [];
  const add = (s: string) => {
    const clean = s.trim();
    if (clean && !checked.includes(clean)) checked.push(clean);
  };

  for (const c of answer.cited ?? []) {
    const rows = c.rows?.length ?? 0;
    const label = c.measure?.name || c.about || c.work?.views?.[0] || "Queried table";
    add(`${label} (${rows} ${rows === 1 ? "row" : "rows"})`);
  }
  for (const d of answer.definitions ?? []) {
    add(`Measure: ${d.name}${d.version ? ` (${d.version})` : ""}`);
  }
  for (const leg of answer.coverage ?? []) {
    const srcText = leg.sources?.length ? leg.sources.join(", ") : `${leg.found} found`;
    const label = [leg.part, srcText].filter(Boolean).join(": ");
    if (label) add(label);
  }
  if (checked.length === 0 && evidence.length > 0) {
    const bySystem = new Map<string, number>();
    for (const ev of evidence) {
      bySystem.set(ev.system, (bySystem.get(ev.system) ?? 0) + 1);
    }
    for (const [sys, count] of bySystem) {
      add(`${sys} (${count} ${count === 1 ? "source" : "sources"})`);
    }
  }
  if (answer.freshness?.as_of) {
    add(`Data as of ${answer.freshness.as_of}`);
  }
  return checked;
}

function matchOptionEvidence(text: string, evidence: readonly DecisionEvidence[]): string[] {
  const hay = text.toLowerCase();
  const matched: string[] = [];
  for (const ev of evidence) {
    const titleLow = ev.title.toLowerCase();
    const sysLow = ev.system.toLowerCase();
    const handleTail = ev.handle.split("/").pop()?.toLowerCase() ?? "";
    const hit =
      (titleLow.length >= 4 && hay.includes(titleLow)) ||
      (handleTail.length >= 4 && hay.includes(handleTail)) ||
      (sysLow.length >= 2 && new RegExp(`\\b${sysLow.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`, "i").test(text));
    if (hit) matched.push(ev.id);
    if (matched.length >= 2) break;
  }
  return matched;
}

/**
 * Pure: parse an Ask AnswerPayload into a crisp Grok-style DecisionBrief:
 * - 1-line direct verdict
 * - Options A / B / C / D with explicit Why + Risk/Tradeoff + matched Evidence
 * - "Why I recommend [A|B|C|D]" backed by clickable Chain-of-Custody evidence
 * - Collapsible Trace / Sources checked list
 */
export function parseDecisionBrief(answer: Answer, fallbackQuestion = ""): DecisionBrief {
  const raw = (answer.direct_answer ?? "").trim();
  const lines = raw
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter(Boolean);

  let verdict = "";
  const parsedOptions = new Map<DecisionOptionId, ParsedOptionFields>();
  let recommendedId: DecisionOptionId = "A";
  let whyRecommended = "";
  let lastOptionId: DecisionOptionId | null = null;

  for (const line of lines) {
    const verdictMatch = /^(?:\*\*)?(?:verdict|answer|bottom line|tl;dr|summary)\s*[:—-]\s*(.+)$/i.exec(line);
    if (verdictMatch && !verdict) {
      verdict = cleanLine(verdictMatch[1]);
      lastOptionId = null;
      continue;
    }

    const optMatch = /^(?:[-*•]\s*)?(?:\*\*)?(?:option\s+)?([ABCD])(?:\*\*)?\s*[:.)-]\s*(.+)$/i.exec(line);
    if (optMatch) {
      const id = optMatch[1].toUpperCase() as DecisionOptionId;
      if (!parsedOptions.has(id)) {
        parsedOptions.set(id, splitOptionFields(optMatch[2]));
      }
      lastOptionId = id;
      continue;
    }

    // Continuation lines attached to the most recently parsed Option (e.g. "Why: ..." / "Risk: ...")
    if (lastOptionId) {
      const optWhy = /^(?:[-*•]\s*)?(?:\*\*)?(?:why(?:\s+it\s+works|\s+recommended)?|upside|benefit)\s*[:—-]\s*(.+)$/i.exec(line);
      if (optWhy) {
        const cur = parsedOptions.get(lastOptionId);
        if (cur && !cur.why) {
          cur.why = cleanLine(optWhy[1]);
          continue;
        }
      }
      const optRisk = /^(?:[-*•]\s*)?(?:\*\*)?(?:key\s+risk|risk\s*\/\s*tradeoff|tradeoff|risk|downside)\s*[:—-]\s*(.+)$/i.exec(line);
      if (optRisk) {
        const cur = parsedOptions.get(lastOptionId);
        if (cur) {
          cur.tradeoff = cleanLine(optRisk[1]);
          continue;
        }
      }
    }

    const whyMatch = /^(?:\*\*)?(?:why(?:\s+i)?\s+recommend(?:\s+option)?\s*([ABCD])?|recommendation|recommended(?:\s+option)?\s*([ABCD])?)\s*[:—-]\s*(.+)$/i.exec(line);
    if (whyMatch) {
      const explicitId = (whyMatch[1] || whyMatch[2] || "").toUpperCase();
      if (explicitId === "A" || explicitId === "B" || explicitId === "C" || explicitId === "D") {
        recommendedId = explicitId;
      }
      const body = cleanLine(whyMatch[3]);
      if (body && !whyRecommended) {
        whyRecommended = body;
      }
      lastOptionId = null;
      continue;
    }
  }

  // Fallback verdict: first crisp non-option sentence
  if (!verdict) {
    const firstProse = lines.find(
      (l) =>
        !/^(?:[-*•]\s*)?(?:\*\*)?(?:option\s+)?[ABCD]\s*[:.)-]/i.test(l) &&
        !/^#{1,3}\s/.test(l),
    );
    const candidate = cleanLine(firstProse ?? raw);
    const firstSentence = /^(.{12,240}?[.!?])(?:\s|$)/.exec(candidate);
    verdict = firstSentence ? firstSentence[1] : candidate.slice(0, 220) || `Reviewed "${fallbackQuestion}".`;
  }

  const evidence = extractDecisionEvidence(answer);
  const sourcesChecked = extractSourcesChecked(answer, evidence);
  const followUps = (answer.follow_ups ?? []).filter((f) => f && f.trim().length > 0);

  // Fill any missing option slots with grounded operational choices (never inventing ERP numbers)
  const fallbacks: Record<DecisionOptionId, ParsedOptionFields> = {
    A: {
      title: followUps[0] ? `Act now: ${followUps[0]}` : "Execute the recommended action now",
      why: "Fastest path to protect schedule and customer commitments.",
      tradeoff: "Confirm linked source records before any external commitment.",
    },
    B: {
      title: followUps[1] ? `Inspect first: ${followUps[1]}` : "Cross-check underlying records before acting",
      why: "Reduces risk of acting on incomplete or shifting dates.",
      tradeoff: "Adds a brief review step before moving forward.",
    },
    C: {
      title: "Launch an Assist agent to prepare draft & checks",
      why: "Offloads gathering emails, numbers, and draft wording while keeping approval with you.",
      tradeoff: "Waits for agent preparation before final sign-off.",
    },
    D: {
      title: "Hold and relay a quick status check to the owner",
      why: "Keeps the team aligned via Outlook or Teams before changing orders.",
      tradeoff: "Delays action until the owner replies.",
    },
  };

  if (!whyRecommended) {
    const sourceNames = evidence.slice(0, 2).map((e) => `${e.system}: ${e.title}`);
    whyRecommended =
      sourceNames.length > 0
        ? `Option ${recommendedId} is directly backed by ${sourceNames.join(" and ")} without waiting on another cycle.`
        : `Option ${recommendedId} directly resolves the current bottleneck with the lowest operational friction.`;
  }

  const options: DecisionOption[] = DECISION_OPTION_IDS.map((id) => {
    const found = parsedOptions.get(id);
    const base = found ?? fallbacks[id];
    const isRec = id === recommendedId;
    const why =
      base.why ||
      (isRec
        ? whyRecommended
        : fallbacks[id].why);
    const evidenceIds = matchOptionEvidence(`${base.title} ${why} ${base.tradeoff}`, evidence);
    return {
      id,
      title: base.title,
      why,
      tradeoff: base.tradeoff,
      recommended: isRec,
      evidenceIds,
    };
  });

  return {
    verdict,
    options,
    recommendedId,
    whyRecommended,
    evidence,
    sourcesChecked,
    latencyMs: typeof answer.latency_ms === "number" ? answer.latency_ms : null,
    outcome: answer.outcome,
    rawAnswer: raw,
    conversationId: answer.conversation_id ?? null,
  };
}

/** Pure: normalize an AssistJob status + pieces into a clear UI stage. */
export function normalizeAssistJobStage(
  job: { status?: string | null; pieces?: readonly { status?: string | null }[] | null },
): AssistJobStage {
  const raw = (job.status ?? "").trim().toLowerCase();
  if (raw === "queued") return "queued";
  if (raw === "running" || raw === "stopping" || raw === "working") return "running";
  if (raw === "prepared") return "prepared";
  if (raw === "completed") return "completed";
  if (raw === "failed" || raw === "error") return "failed";
  if (raw === "stopped") return "stopped";
  if (raw === "finished" || raw === "done") {
    const pieces = Array.isArray(job.pieces) ? job.pieces : [];
    const hasPrepared = pieces.some((p) => p.status === "prepared");
    return hasPrepared ? "prepared" : "completed";
  }
  return "running";
}

export function isAssistJobTerminal(stage: AssistJobStage): boolean {
  return stage === "prepared" || stage === "completed" || stage === "failed" || stage === "stopped";
}

/** Pure: direct deep link to the Assist job (Ready tab once prepared/completed, Working tab while active). */
export function buildAssistJobHref(jobId: string | null | undefined, stage: AssistJobStage): string {
  const cleanId = (jobId ?? "").trim();
  if (stage === "prepared" || stage === "completed") {
    return cleanId ? `/assist?tab=ready&job=${encodeURIComponent(cleanId)}` : "/assist?tab=ready";
  }
  return cleanId ? `/assist?tab=working&job=${encodeURIComponent(cleanId)}` : "/assist?tab=working";
}

/** Pure: format live elapsed seconds cleanly ("0s", "14s", "1m 05s"). */
export function formatElapsedSeconds(startedAtMs: number, nowMs: number): string {
  const totalSec = Math.max(0, Math.floor((nowMs - startedAtMs) / 1000));
  if (totalSec < 60) return `${totalSec}s`;
  const mins = Math.floor(totalSec / 60);
  const rem = totalSec % 60;
  return `${mins}m ${String(rem).padStart(2, "0")}s`;
}

/** Compress arbitrary text into a tight 2-line update suitable for Outlook or Teams relay. */
export function compressToTwoLines(rawText: string, fallbackTopic = ""): [string, string] {
  const cleanedLines = rawText
    .split(/\r?\n/)
    .map((l) => cleanLine(l).replace(/^(?:line\s*[12]|status|next step|update|ask)\s*[:—-]\s*/i, ""))
    .filter((l) => l.length > 0 && !/^(?:hi|hello|hey|dear|best|thanks|regards)\b/i.test(l));

  if (cleanedLines.length >= 2) {
    return [cleanedLines[0].slice(0, 220), cleanedLines[1].slice(0, 220)];
  }
  const single = cleanedLines[0] ?? cleanLine(fallbackTopic);
  if (!single) {
    return ["Status update ready for review.", "Please confirm next step."];
  }
  const sentences = single.split(/(?<=[.!?])\s+/).filter(Boolean);
  if (sentences.length >= 2) {
    return [sentences[0].slice(0, 220), sentences.slice(1).join(" ").slice(0, 220)];
  }
  return [single.slice(0, 220), "Please confirm next step or reply if adjustments are needed."];
}

/** Resolve evidence items into absolute clickable source links for Outlook and Teams bodies. */
export function formatEvidenceLinks(
  evidence: readonly DecisionEvidence[],
  origin?: string,
): RelaySourceLink[] {
  const cleanOrigin = (origin ?? "").replace(/\/+$/, "");
  const out: RelaySourceLink[] = [];
  const seen = new Set<string>();
  for (const ev of evidence) {
    const rawUrl = ev.externalUrl || ev.openUrl;
    if (!rawUrl) continue;
    const url = rawUrl.startsWith("/") && cleanOrigin ? `${cleanOrigin}${rawUrl}` : rawUrl;
    if (seen.has(url)) continue;
    seen.add(url);
    out.push({
      label: `${ev.system} · ${ev.title}`,
      url,
    });
    if (out.length >= 5) break;
  }
  return out;
}

/**
 * Build an Outlook Web compose deep link (`https://outlook.office.com/mail/deeplink/compose?...`).
 * Strictly opens a draft in Outlook for human review; NEVER auto-sends.
 */
export function buildOutlookComposeHref(opts: {
  to?: string;
  subject: string;
  body: string;
}): string {
  const params = new URLSearchParams();
  const to = (opts.to ?? "").trim();
  const subject = opts.subject.trim();
  const body = opts.body.trim();
  if (to) params.set("to", to);
  if (subject) params.set("subject", subject);
  if (body) params.set("body", body);
  return `https://outlook.office.com/mail/deeplink/compose?${params.toString()}`;
}

/** Build a safe confirmation-gated Outlook `mailto:` draft URL (opens draft, never auto-sends). */
export function buildMailtoHref(recipientEmail: string, subject: string, body: string): string {
  const to = recipientEmail.trim();
  const params = new URLSearchParams();
  if (subject.trim()) params.set("subject", subject.trim());
  if (body.trim()) params.set("body", body.trim());
  const query = params.toString();
  return `mailto:${encodeURIComponent(to)}${query ? `?${query}` : ""}`;
}

/** Build a safe Teams chat compose link (opens prefilled compose box, never auto-sends). */
export function buildTeamsChatHref(recipientEmail: string, body: string): string {
  const params = new URLSearchParams();
  if (recipientEmail.trim()) params.set("users", recipientEmail.trim());
  if (body.trim()) params.set("message", body.trim());
  return `https://teams.microsoft.com/l/chat/0/0?${params.toString()}`;
}

/** Format a clean Markdown/plain-text Teams-ready card (Decision + Why + Source links). */
export function buildTeamsRelayCard(opts: {
  title?: string;
  decision: string;
  why?: string;
  optionLabel?: string;
  body?: string;
  sources?: readonly RelaySourceLink[];
}): string {
  const lines: string[] = [];
  if (opts.title?.trim()) {
    lines.push(`**${opts.title.trim()}**`);
  }
  if (opts.optionLabel?.trim()) {
    lines.push(`**Chosen:** ${opts.optionLabel.trim()}`);
  }
  if (opts.decision.trim()) {
    lines.push(`**Decision:** ${opts.decision.trim()}`);
  }
  if (opts.why?.trim()) {
    lines.push(`**Why:** ${opts.why.trim()}`);
  }
  if (opts.body?.trim() && opts.body.trim() !== opts.decision.trim()) {
    lines.push(opts.body.trim());
  }
  const sources = opts.sources ?? [];
  if (sources.length > 0) {
    lines.push("**Sources:**");
    for (const s of sources) {
      lines.push(`- ${s.label}: ${s.url}`);
    }
  }
  return lines.join("\n");
}

/** Pure: prefill an editable Outlook/Teams relay draft from a DecisionBrief and selected option. */
export function buildBriefRelaySeed(opts: {
  brief: DecisionBrief;
  question?: string;
  selectedOptionId?: DecisionOptionId | "OTHER";
  customText?: string;
  origin?: string;
}): {
  subject: string;
  line1: string;
  line2: string;
  body: string;
  why: string;
  optionLabel: string;
  sources: RelaySourceLink[];
} {
  const { brief, question, selectedOptionId, customText, origin } = opts;
  const sources = formatEvidenceLinks(brief.evidence, origin);

  let optionLabel = "";
  let actionLine = "";
  let whyLine = brief.whyRecommended;

  if (selectedOptionId === "OTHER" && customText?.trim()) {
    optionLabel = `Custom direction: ${customText.trim()}`;
    actionLine = `Next step: ${customText.trim()}`;
  } else {
    const targetId = selectedOptionId && selectedOptionId !== "OTHER" ? selectedOptionId : brief.recommendedId;
    const opt = brief.options.find((o) => o.id === targetId);
    if (opt) {
      optionLabel = `Option ${opt.id}: ${opt.title}`;
      actionLine = `Decision (Option ${opt.id}): ${opt.title}.`;
      whyLine = opt.why || brief.whyRecommended;
    } else {
      actionLine = `Next step: ${brief.whyRecommended}`;
    }
  }

  const subjectBase = (question ?? "").trim() || brief.verdict;
  const subject = `Decision: ${subjectBase.replace(/[.!?]+$/, "").slice(0, 68)}`;
  const line1 = brief.verdict;
  const line2 = actionLine;

  const bodyParts = [
    line1,
    line2,
    whyLine ? `Why: ${whyLine}` : "",
    sources.length > 0
      ? ["Sources:", ...sources.map((s) => `- ${s.label}: ${s.url}`)].join("\n")
      : "",
  ].filter(Boolean);

  return {
    subject,
    line1,
    line2,
    body: bodyParts.join("\n\n"),
    why: whyLine,
    optionLabel,
    sources,
  };
}

/** Pure: assemble a complete RelayDraft with Outlook Web compose, mailto, Teams link, and Teams card (preview-only). */
export function buildRelayDraft(opts: {
  recipient: string;
  recipientEmail?: string;
  channel: RelayChannel;
  subject?: string;
  rawText: string;
  bodyOverride?: string;
  why?: string;
  optionLabel?: string;
  sources?: readonly RelaySourceLink[];
  fallbackTopic?: string;
}): RelayDraft {
  const recipient = opts.recipient.trim() || "Operations Lead";
  const recipientEmail = (opts.recipientEmail ?? "").trim();
  const lines = compressToTwoLines(opts.rawText, opts.fallbackTopic);
  const sources = [...(opts.sources ?? [])];

  const baseBody = opts.bodyOverride?.trim()
    ? opts.bodyOverride.trim()
    : [
        `${lines[0]}\n${lines[1]}`,
        sources.length > 0
          ? ["Sources:", ...sources.map((s) => `- ${s.label}: ${s.url}`)].join("\n")
          : "",
      ]
        .filter(Boolean)
        .join("\n\n");

  const subject =
    opts.subject?.trim() ||
    `Quick update: ${lines[0].replace(/[.!?]+$/, "").slice(0, 68)}`;

  const teamsCardMarkdown = buildTeamsRelayCard({
    title: subject,
    decision: lines[0],
    optionLabel: opts.optionLabel,
    why: opts.why || lines[1],
    sources,
  });

  const teamsMessage = sources.length > 0 || opts.why ? teamsCardMarkdown : baseBody;

  return {
    recipient,
    recipientEmail,
    channel: opts.channel,
    subject,
    lines,
    body: baseBody,
    sources,
    outlookHref: buildOutlookComposeHref({ to: recipientEmail, subject, body: baseBody }),
    mailtoHref: buildMailtoHref(recipientEmail, subject, baseBody),
    teamsHref: buildTeamsChatHref(recipientEmail, teamsMessage),
    teamsCardMarkdown,
  };
}
