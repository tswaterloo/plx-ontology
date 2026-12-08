import type { components } from "./openapi";
import { typeLabel } from "./format";
import type { Answer, Brief } from "./types";

export type InstructContext = components["schemas"]["InstructContext"];
export type AnswerChart = NonNullable<Answer["charts"]>[number];

export type AskPortKind =
  | "brief"
  | "meeting"
  | "weekly"
  | "followup"
  | "record"
  | "insight"
  | "assist"
  | "document";

export interface AskPortMeta {
  label: string;
  value: string;
}

export interface AskPortRecordRef {
  object_id: string;
  type: string;
  label: string;
}

export interface AskPortPayload {
  id: string;
  kind: AskPortKind;
  title: string;
  subtitle?: string;
  backHref?: string;
  backLabel?: string;
  objectId?: string;
  source?: string;
  context?: InstructContext;
  summaryMarkdown?: string;
  metadata?: AskPortMeta[];
  linkedRecords?: AskPortRecordRef[];
  suggestedPrompts?: string[];
  prefillPrompt?: string;
  autoSubmit?: boolean;
  matchQuery?: string;
  sql?: string;
  createdAt: string;
}

export interface AskPortInput extends Omit<AskPortPayload, "id" | "createdAt"> {
  id?: string;
}

export interface InsightsPortPayload {
  id: string;
  title: string;
  question?: string;
  summary?: string;
  sql?: string;
  chart?: AnswerChart;
  charts?: AnswerChart[];
  backHref?: string;
  createdAt: string;
}

export interface InsightsPortInput extends Omit<InsightsPortPayload, "id" | "createdAt"> {
  id?: string;
}

export interface AssistPortPayload {
  id: string;
  mode: "switch" | "job";
  title: string;
  instruction: string;
  summary?: string;
  sourceQuestion?: string;
  backHref?: string;
  createdAt: string;
}

export interface AssistPortInput extends Omit<AssistPortPayload, "id" | "createdAt"> {
  id?: string;
}

export const ASK_PORT_STORAGE_KEY = "plx.ask.port.v1";
export const INSIGHTS_PORT_STORAGE_KEY = "plx.insights.port.v1";
export const ASSIST_PORT_STORAGE_KEY = "plx.assist.port.v1";

const MAX_ASK_PORT_ITEMS = 8;
const PORT_TTL_MS = 4 * 60 * 60 * 1000;
const MAX_SUMMARY_CHARS = 3600;
const MAX_SQL_CHARS = 1200;
const MAX_PROMPT_PREFIX_CHARS = 3200;

interface AskPortStore {
  latestId: string | null;
  items: Record<string, AskPortPayload>;
}

const PORT_KIND_LABELS: Record<AskPortKind, string> = {
  brief: "Brief",
  meeting: "Meeting",
  weekly: "Weekly review",
  followup: "Follow-up",
  record: "Record",
  insight: "Chart tile",
  assist: "Assist item",
  document: "Document",
};

export function askPortKindLabel(kind: AskPortKind): string {
  return PORT_KIND_LABELS[kind] ?? "Context";
}

function makePortId(prefix = "p"): string {
  const timePart = Date.now().toString(36);
  const randPart = Math.random().toString(36).slice(2, 7);
  return `${prefix}_${timePart}_${randPart}`;
}

function safeTrim(text: string | null | undefined, max: number): string | undefined {
  if (!text) return undefined;
  const normalized = text.trim();
  if (!normalized) return undefined;
  if (normalized.length <= max) return normalized;
  return `${normalized.slice(0, max - 3).trimEnd()}...`;
}

function isFresh(createdAt: string | undefined): boolean {
  if (!createdAt) return false;
  const ts = Date.parse(createdAt);
  if (Number.isNaN(ts)) return false;
  return Date.now() - ts <= PORT_TTL_MS;
}

function readStorage<T>(key: string): T | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.sessionStorage.getItem(key);
    if (!raw) return null;
    return JSON.parse(raw) as T;
  } catch {
    return null;
  }
}

function writeStorage(key: string, value: unknown): boolean {
  if (typeof window === "undefined") return false;
  try {
    window.sessionStorage.setItem(key, JSON.stringify(value));
    return true;
  } catch {
    return false;
  }
}

function removeStorage(key: string): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.removeItem(key);
  } catch {
    // ignore storage access errors
  }
}

function loadAskStore(): AskPortStore {
  const parsed = readStorage<AskPortStore>(ASK_PORT_STORAGE_KEY);
  if (!parsed || typeof parsed !== "object" || !parsed.items || typeof parsed.items !== "object") {
    return { latestId: null, items: {} };
  }
  const freshItems: Record<string, AskPortPayload> = {};
  for (const [id, item] of Object.entries(parsed.items)) {
    if (item && typeof item === "object" && isFresh(item.createdAt)) {
      freshItems[id] = item;
    }
  }
  const latestId = parsed.latestId && freshItems[parsed.latestId] ? parsed.latestId : null;
  return { latestId, items: freshItems };
}

function saveAskStore(store: AskPortStore): void {
  const entries = Object.entries(store.items)
    .sort((a, b) => (b[1].createdAt > a[1].createdAt ? 1 : -1))
    .slice(0, MAX_ASK_PORT_ITEMS);
  if (entries.length === 0) {
    removeStorage(ASK_PORT_STORAGE_KEY);
    return;
  }
  const items = Object.fromEntries(entries);
  const latestId = store.latestId && items[store.latestId] ? store.latestId : entries[0][0];
  writeStorage(ASK_PORT_STORAGE_KEY, { latestId, items });
}

export function askPortHref(id: string, extra?: Record<string, string | undefined>): string {
  const params = new URLSearchParams();
  params.set("port", id);
  if (extra) {
    for (const [k, v] of Object.entries(extra)) {
      if (v) params.set(k, v);
    }
  }
  return `/ask?${params.toString()}`;
}

const HIDDEN_PORT_META_LABEL = /^(?:record\s*id|object[_\s]*id|row[_\s]*count|unread[_\s]*cells)$/i;
const PETRA_EMAIL_ANGLE_RE = /\s*<[^>\s]+@petrasoap\.com>/gi;
const PETRA_EMAIL_BARE_RE = /\b[A-Za-z0-9._%+-]+@petrasoap\.com\b/gi;

function humanizePortRecordType(type: string): string {
  const t = type.trim();
  if (!t) return "Record";
  if (t.length <= 4 && t === t.toUpperCase()) return t;
  return typeLabel(t) || t;
}

export function cleanPortMetaValue(label: string, raw: string): string {
  let v = raw.trim();
  if (!v) return "";
  if (/^record\s*type$/i.test(label.trim())) {
    return humanizePortRecordType(v);
  }
  v = v
    .replace(PETRA_EMAIL_ANGLE_RE, "")
    .replace(PETRA_EMAIL_BARE_RE, "")
    .replace(/\(\s*\)/g, "")
    .replace(/\s*,\s*(?:,\s*)+/g, ", ")
    .replace(/^[\s,;·-]+|[\s,;·-]+$/g, "")
    .replace(/\s{2,}/g, " ")
    .trim();
  return v;
}

export function normalizePortMetaLabel(label: string): string {
  const t = label.trim();
  if (/^read\s+as\s+of$/i.test(t) || /^as\s+of$/i.test(t)) return "As of";
  if (/^time$/i.test(t)) return "When";
  return t;
}

export function sanitizePortMetadata(metadata?: AskPortMeta[]): AskPortMeta[] | undefined {
  if (!metadata) return undefined;
  const out: AskPortMeta[] = [];
  for (const m of metadata) {
    const rawLabel = m.label.trim();
    if (!rawLabel || HIDDEN_PORT_META_LABEL.test(rawLabel)) continue;
    const label = normalizePortMetaLabel(rawLabel);
    const value = cleanPortMetaValue(label, m.value);
    if (!value) continue;
    out.push({ label, value });
  }
  return out.slice(0, 14);
}

export function portToAsk(input: AskPortInput): AskPortPayload {
  const id = input.id || makePortId("ask");
  const payload: AskPortPayload = {
    ...input,
    id,
    title: input.title.trim() || "Ported context",
    subtitle: safeTrim(input.subtitle, 220),
    summaryMarkdown: safeTrim(input.summaryMarkdown, MAX_SUMMARY_CHARS),
    sql: safeTrim(input.sql, MAX_SQL_CHARS),
    metadata: sanitizePortMetadata(input.metadata),
    linkedRecords: input.linkedRecords?.filter((r) => r.object_id && r.label).slice(0, 12),
    suggestedPrompts: input.suggestedPrompts?.map((s) => s.trim()).filter(Boolean).slice(0, 6),
    prefillPrompt: safeTrim(input.prefillPrompt, 1200),
    createdAt: new Date().toISOString(),
  };

  const store = loadAskStore();
  store.items[id] = payload;
  store.latestId = id;
  saveAskStore(store);
  return payload;
}

export function readAskPort(id?: string | null): AskPortPayload | null {
  const store = loadAskStore();
  if (id && id !== "1" && id !== "latest") {
    return store.items[id] ?? null;
  }
  if (!store.latestId) return null;
  return store.items[store.latestId] ?? null;
}

export function peekAskPort(id?: string | null): AskPortPayload | null {
  return readAskPort(id);
}

export function consumeAskPort(
  id?: string | null,
  match?: { query?: string | null; objectId?: string | null },
): AskPortPayload | null {
  const store = loadAskStore();
  const targetId =
    id && id !== "1" && id !== "latest"
      ? id
      : store.latestId;
  if (!targetId) return null;
  const item = store.items[targetId];
  if (!item) return null;

  if (match && !id) {
    const queryOk = !item.matchQuery || !match.query || item.matchQuery === match.query;
    const objOk = !item.objectId || !match.objectId || item.objectId === match.objectId;
    if (!queryOk || !objOk) {
      return null;
    }
  }

  delete store.items[targetId];
  if (store.latestId === targetId) {
    store.latestId = null;
  }
  saveAskStore(store);
  return item;
}

export function clearAskPort(id?: string | null): void {
  if (!id) {
    removeStorage(ASK_PORT_STORAGE_KEY);
    return;
  }
  const store = loadAskStore();
  delete store.items[id];
  if (store.latestId === id) {
    store.latestId = null;
  }
  saveAskStore(store);
}

function isRawJsonObjectId(objectId: string): boolean {
  return objectId.includes("{") || objectId.includes("}") || objectId.length > 80;
}

const PORTED_CONTEXT_HEADER_RE = /^\[Ported\s+context:\s*([^\]]+?)\]/i;
const PORTED_CONTEXT_FOOTER_RE =
  /\n?---\s*\n?\s*Use the ported context above together with verified workspace records to answer\.\s*/i;
const PORTED_CONTEXT_TRUNCATED_HEADER_RE = /^\[Ported\s+context:\s*(.+)$/i;

/**
 * Split a persisted or wire-encoded Ask prompt that starts with
 * `[Ported context: Kind - Title] ... --- Use the ported context above ...`
 * into a clean display badge (`Kind · Title`) and the user's clean question.
 * Also handles already-truncated titles like `[Ported Context: Meeting - Weekly`.
 */
export function stripPortedContextPrefix(raw: string): {
  portedBadge?: string;
  cleanQuestion: string;
} {
  const trimmed = (raw ?? "").trim();
  if (!trimmed) return { cleanQuestion: "" };

  const headerIdx = trimmed.search(/\[Ported\s+context:/i);
  if (headerIdx < 0) return { cleanQuestion: trimmed };

  // Only treat as a ported prefix when it starts the prompt (or immediately follows a Focus prefix).
  const beforeHeader = trimmed.slice(0, headerIdx).trim();
  if (beforeHeader && !/^Focus\s+on\s+[^:]{1,180}:\s*$/i.test(beforeHeader)) {
    return { cleanQuestion: trimmed };
  }

  const fromHeader = trimmed.slice(headerIdx);
  const headerMatch = PORTED_CONTEXT_HEADER_RE.exec(fromHeader);

  const formatBadge = (inner: string): { badge: string; title: string } => {
    const cleaned = inner.replace(/\]$/, "").trim();
    const dashIdx = cleaned.indexOf(" - ");
    if (dashIdx > 0) {
      const kind = cleaned.slice(0, dashIdx).trim();
      const title = cleaned.slice(dashIdx + 3).trim();
      return {
        badge: title ? `${kind} · ${title}` : kind,
        title: title || kind,
      };
    }
    return { badge: cleaned, title: cleaned };
  };

  if (headerMatch) {
    const { badge, title } = formatBadge(headerMatch[1]);
    const footerMatch = PORTED_CONTEXT_FOOTER_RE.exec(fromHeader);
    if (footerMatch) {
      const afterFooter = fromHeader.slice(footerMatch.index + footerMatch[0].length).trim();
      return {
        portedBadge: badge || undefined,
        cleanQuestion: afterFooter || title || trimmed,
      };
    }
    const afterHeader = fromHeader.slice(headerMatch[0].length).trim();
    // If there is no footer (e.g. a server-truncated title), prefer the title from the header.
    return {
      portedBadge: badge || undefined,
      cleanQuestion: title || afterHeader || trimmed,
    };
  }

  const truncMatch = PORTED_CONTEXT_TRUNCATED_HEADER_RE.exec(fromHeader);
  if (truncMatch) {
    const { badge, title } = formatBadge(truncMatch[1]);
    return {
      portedBadge: badge || undefined,
      cleanQuestion: title || trimmed,
    };
  }

  return { cleanQuestion: trimmed };
}

export function formatPortedContextForAsk(payload: AskPortPayload): string {
  const lines: string[] = [];
  lines.push(`[Ported context: ${askPortKindLabel(payload.kind)} - ${payload.title}]`);
  if (payload.subtitle) {
    lines.push(payload.subtitle);
  }
  if (payload.metadata && payload.metadata.length > 0) {
    lines.push("Details:");
    for (const row of payload.metadata.slice(0, 10)) {
      lines.push(`- ${row.label}: ${row.value}`);
    }
  }
  if (payload.linkedRecords && payload.linkedRecords.length > 0) {
    lines.push("Linked records:");
    for (const rec of payload.linkedRecords.slice(0, 8)) {
      const id = rec.object_id?.trim() ?? "";
      lines.push(
        id && !isRawJsonObjectId(id)
          ? `- ${rec.label} (${rec.type}: ${id})`
          : `- ${rec.label} (${rec.type})`,
      );
    }
  }
  if (payload.sql) {
    lines.push("SQL query:");
    lines.push(payload.sql);
  }
  if (payload.summaryMarkdown) {
    lines.push("Context summary:");
    const headerLen = lines.join("\n").length;
    const budget = Math.max(400, MAX_PROMPT_PREFIX_CHARS - headerLen - 90);
    lines.push(safeTrim(payload.summaryMarkdown, budget) ?? "");
  }
  lines.push("---");
  lines.push("Use the ported context above together with verified workspace records to answer.");
  return safeTrim(lines.join("\n"), MAX_PROMPT_PREFIX_CHARS) ?? "";
}

export function portToInsights(input: InsightsPortInput): InsightsPortPayload {
  const payload: InsightsPortPayload = {
    ...input,
    id: input.id || makePortId("ins"),
    title: input.title.trim() || "Saved answer",
    question: safeTrim(input.question, 600),
    summary: safeTrim(input.summary, 2400),
    sql: safeTrim(input.sql, MAX_SQL_CHARS),
    createdAt: new Date().toISOString(),
  };
  writeStorage(INSIGHTS_PORT_STORAGE_KEY, payload);
  return payload;
}

export function peekInsightsPort(): InsightsPortPayload | null {
  const parsed = readStorage<InsightsPortPayload>(INSIGHTS_PORT_STORAGE_KEY);
  if (!parsed || !isFresh(parsed.createdAt)) return null;
  return parsed;
}

export function consumeInsightsPort(): InsightsPortPayload | null {
  const parsed = peekInsightsPort();
  if (!parsed) return null;
  removeStorage(INSIGHTS_PORT_STORAGE_KEY);
  return parsed;
}

export function clearInsightsPort(): void {
  removeStorage(INSIGHTS_PORT_STORAGE_KEY);
}

export function portToAssist(input: AssistPortInput): AssistPortPayload {
  const payload: AssistPortPayload = {
    ...input,
    id: input.id || makePortId("ast"),
    title: input.title.trim() || "Assist task",
    instruction: safeTrim(input.instruction, 1800) ?? "",
    summary: safeTrim(input.summary, 2000),
    sourceQuestion: safeTrim(input.sourceQuestion, 600),
    createdAt: new Date().toISOString(),
  };
  writeStorage(ASSIST_PORT_STORAGE_KEY, payload);
  return payload;
}

export function peekAssistPort(): AssistPortPayload | null {
  const parsed = readStorage<AssistPortPayload>(ASSIST_PORT_STORAGE_KEY);
  if (!parsed || !isFresh(parsed.createdAt)) return null;
  return parsed;
}

export function consumeAssistPort(): AssistPortPayload | null {
  const parsed = peekAssistPort();
  if (!parsed) return null;
  removeStorage(ASSIST_PORT_STORAGE_KEY);
  return parsed;
}

export function clearAssistPort(): void {
  removeStorage(ASSIST_PORT_STORAGE_KEY);
}

function cleanReadableText(value: string): string {
  return value.replace(/\s+/g, " ").trim();
}

function formatBriefFigureLine(f: { label: string; value?: string | null; unit?: string | null; currency?: string | null; delta?: string | null; note?: string | null }): string {
  const val = f.value == null ? "Not read" : f.currency ? `${f.value} ${f.currency}` : f.unit === "percent" ? `${f.value}%` : f.value;
  const delta = f.delta ? ` (delta ${f.delta})` : "";
  const note = f.note ? ` - ${f.note}` : "";
  return `- **${f.label}**: ${val}${delta}${note}`;
}

function briefSectionsToMarkdown(brief: Brief): string {
  const parts: string[] = [];
  const sections = brief.sections ?? [];
  for (const sec of sections.slice(0, 6)) {
    const lines: string[] = [];
    if (sec.note?.trim()) lines.push(sec.note.trim());
    for (const fig of (sec.figures ?? []).slice(0, 6)) {
      lines.push(formatBriefFigureLine(fig));
    }
    for (const row of (sec.rows ?? []).slice(0, 6)) {
      const detail = row.detail ? ` - ${row.detail}` : "";
      const ref = row.object ? ` [${row.object.label}]` : "";
      const who = row.who ? ` (${row.who})` : "";
      lines.push(`- ${row.label}${ref}${detail}${who}`);
    }
    if (lines.length > 0) {
      parts.push(`**${sec.title}**\n\n${lines.join("\n")}`);
    }
  }
  return parts.join("\n\n");
}

function collectBriefRecords(brief: Brief): AskPortRecordRef[] {
  const seen = new Set<string>();
  const out: AskPortRecordRef[] = [];
  const add = (r?: { object_id: string; type: string; label: string } | null) => {
    if (!r || !r.object_id || seen.has(r.object_id)) return;
    seen.add(r.object_id);
    out.push({ object_id: r.object_id, type: r.type, label: r.label });
  };
  add(brief.subject ?? null);
  for (const p of brief.parties ?? []) add(p);
  for (const sec of brief.sections ?? []) {
    for (const row of sec.rows ?? []) {
      add(row.object ?? null);
    }
  }
  return out;
}

export function briefPortPayload(
  brief: Brief,
  opts?: {
    backHref?: string;
    backLabel?: string;
    prefillPrompt?: string;
    autoSubmit?: boolean;
    matchQuery?: string;
    kind?: "brief" | "weekly" | "meeting";
  },
): AskPortInput {
  const kind: AskPortKind = opts?.kind ?? (brief.kind === "weekly" ? "weekly" : brief.kind === "meeting" ? "meeting" : "brief");
  const title = cleanReadableText(brief.title);
  const metadata: AskPortMeta[] = [];
  if (brief.when) metadata.push({ label: "When", value: brief.when });
  if (brief.as_of) metadata.push({ label: "Read as of", value: brief.as_of });
  const partyNames = (brief.parties ?? []).map((p) => p.label).filter(Boolean);
  if (partyNames.length > 0) {
    metadata.push({ label: "Parties", value: partyNames.slice(0, 5).join(", ") });
  }
  if (brief.basis && brief.basis.trim()) {
    metadata.push({ label: "Basis", value: brief.basis.trim().slice(0, 140) });
  }

  const subject = brief.subject;
  const context: InstructContext | undefined = subject
    ? { kind: "brief", object_type: subject.type, object_id: subject.object_id }
    : undefined;

  const suggestedPrompts =
    kind === "weekly"
      ? [
          "What shifted most this week and why?",
          "Which open risks need an owner today?",
          "Draft an executive Monday status update from this review.",
        ]
      : [
          `What should I know and decide before ${title}?`,
          "Which linked POs, suppliers, or deliveries have open risks?",
          "Draft concise talking points and owners for this meeting.",
        ];

  return {
    kind,
    title,
    subtitle: partyNames.length > 0 ? partyNames.slice(0, 3).join(", ") : brief.when || `As of ${brief.as_of}`,
    backHref: opts?.backHref,
    backLabel: opts?.backLabel ?? (kind === "weekly" ? "Weekly review" : "Brief"),
    objectId: subject?.object_id,
    context,
    summaryMarkdown: briefSectionsToMarkdown(brief),
    metadata,
    linkedRecords: collectBriefRecords(brief),
    suggestedPrompts,
    prefillPrompt: opts?.prefillPrompt,
    autoSubmit: opts?.autoSubmit,
    matchQuery: opts?.matchQuery,
  };
}

export type MeetingInviteeLike = string | { name: string };

export interface MeetingSheetLike {
  object: { object_id: string; type: string; label: string };
  when?: string;
  organizer?: MeetingInviteeLike | null;
  attendees?: MeetingInviteeLike[];
  invitees?: MeetingInviteeLike[];
  agenda?: string | null;
  open_items?: { label: string; detail?: string | null; date?: string | null }[] | null;
  brief?: string | null;
  notes?: string | null;
  prep?: { title?: string; items?: { label: string; note?: string | null; record?: { object_id: string; type: string; label: string } | null }[] }[] | null;
}

function inviteeName(person: MeetingInviteeLike | null | undefined): string {
  if (!person) return "";
  return typeof person === "string" ? person : person.name;
}

export function meetingPortPayload(
  meeting: MeetingSheetLike,
  brief?: Brief | null,
  opts?: { backHref?: string; prefillPrompt?: string; autoSubmit?: boolean; matchQuery?: string },
): AskPortInput {
  const orgName = inviteeName(meeting.organizer);
  const rawPeople = meeting.attendees?.length ? meeting.attendees : meeting.invitees ?? [];
  const people = rawPeople.map(inviteeName).filter(Boolean);

  if (brief) {
    const base = briefPortPayload(brief, {
      kind: "meeting",
      backHref: opts?.backHref,
      backLabel: "Meeting",
      prefillPrompt: opts?.prefillPrompt,
      autoSubmit: opts?.autoSubmit,
      matchQuery: opts?.matchQuery,
    });
    const extraMeta: AskPortMeta[] = [...(base.metadata ?? [])];
    if (orgName && !extraMeta.some((m) => m.label === "Organizer")) {
      extraMeta.unshift({ label: "Organizer", value: orgName });
    }
    if (people.length > 0 && !extraMeta.some((m) => m.label === "Attendees")) {
      extraMeta.push({ label: "Attendees", value: people.slice(0, 6).join(", ") });
    }
    const extraParts = [base.summaryMarkdown];
    if (meeting.agenda?.trim() && !base.summaryMarkdown?.includes(meeting.agenda.trim().slice(0, 40))) {
      extraParts.push(`**Agenda**\n\n${meeting.agenda.trim()}`);
    }
    return {
      ...base,
      summaryMarkdown: extraParts.filter(Boolean).join("\n\n"),
      metadata: extraMeta.slice(0, 12),
    };
  }

  const metadata: AskPortMeta[] = [];
  if (meeting.when) metadata.push({ label: "When", value: meeting.when });
  if (orgName) metadata.push({ label: "Organizer", value: orgName });
  if (people.length > 0) metadata.push({ label: "Attendees", value: people.slice(0, 6).join(", ") });

  const sections: string[] = [];
  if (meeting.brief) sections.push(meeting.brief.trim());
  if (meeting.agenda?.trim()) sections.push(`**Agenda**\n\n${meeting.agenda.trim()}`);
  if (meeting.open_items && meeting.open_items.length > 0) {
    const openLines = meeting.open_items
      .slice(0, 8)
      .map((i) => `- ${i.label.replace(/^Action item: /, "")}${i.detail ? ` - ${i.detail}` : ""}`);
    sections.push(`**Open from earlier meetings**\n\n${openLines.join("\n")}`);
  }
  if (meeting.notes) sections.push(`**Notes**\n\n${meeting.notes.trim()}`);
  const linkedRecords: AskPortRecordRef[] = [meeting.object];
  const seen = new Set<string>([meeting.object.object_id]);

  for (const sec of meeting.prep ?? []) {
    const lines = (sec.items ?? []).slice(0, 6).map((item) => {
      if (item.record && !seen.has(item.record.object_id)) {
        seen.add(item.record.object_id);
        linkedRecords.push(item.record);
      }
      return `- ${item.label}${item.note ? ` - ${item.note}` : ""}`;
    });
    if (lines.length > 0) {
      sections.push(`**${sec.title || "Prep"}**\n\n${lines.join("\n")}`);
    }
  }

  return {
    kind: "meeting",
    title: cleanReadableText(meeting.object.label),
    subtitle: meeting.when ? `Meeting ${meeting.when}` : "Meeting brief",
    backHref: opts?.backHref,
    backLabel: "Meeting",
    objectId: meeting.object.object_id,
    context: { kind: "brief", object_type: meeting.object.type, object_id: meeting.object.object_id },
    summaryMarkdown: sections.join("\n\n"),
    metadata,
    linkedRecords,
    suggestedPrompts: [
      `Prepare me for "${cleanReadableText(meeting.object.label)}"`,
      "What decisions and open risks need resolution here?",
      "Which orders or suppliers should I review before this call?",
    ],
    prefillPrompt: opts?.prefillPrompt,
    autoSubmit: opts?.autoSubmit,
    matchQuery: opts?.matchQuery,
  };
}

export interface FollowUpLike {
  meeting_id?: string | null;
  title?: string | null;
  meeting_title?: string | null;
  summary?: string | null;
  when?: string | null;
  attendees?: string[] | null;
  decisions?: (string | { text?: string; title?: string; owner?: string | null })[] | null;
  action_items?: { title?: string; text?: string; action?: string; owner?: string | null; due?: string | null; due_date?: string | null; status?: string | null }[] | null;
  open_questions?: string[] | null;
  risks?: string[] | null;
  linked_records?: AskPortRecordRef[] | null;
}

export function followUpPortPayload(followUp: FollowUpLike, opts?: { backHref?: string }): AskPortInput {
  const title = cleanReadableText(followUp.title || followUp.meeting_title || "Meeting follow-up");
  const metadata: AskPortMeta[] = [];
  if (followUp.when) metadata.push({ label: "When", value: followUp.when });
  if (followUp.attendees && followUp.attendees.length > 0) {
    metadata.push({ label: "Attendees", value: followUp.attendees.slice(0, 6).join(", ") });
  }

  const parts: string[] = [];
  if (followUp.summary) parts.push(followUp.summary.trim());

  const decisions = (followUp.decisions ?? [])
    .map((d) => (typeof d === "string" ? d : d.text || d.title || ""))
    .filter(Boolean)
    .slice(0, 8);
  if (decisions.length > 0) {
    parts.push(`**Decisions**\n${decisions.map((d) => `- ${d}`).join("\n")}`);
  }

  const actions = (followUp.action_items ?? [])
    .map((a) => {
      const text = a.title || a.text || a.action || "";
      if (!text) return "";
      const meta = [a.owner, a.due || a.due_date, a.status].filter(Boolean).join(" / ");
      return meta ? `- ${text} (${meta})` : `- ${text}`;
    })
    .filter(Boolean)
    .slice(0, 10);
  if (actions.length > 0) {
    parts.push(`**Open actions**\n${actions.join("\n")}`);
  }

  const risks = (followUp.risks ?? []).filter(Boolean).slice(0, 6);
  if (risks.length > 0) {
    parts.push(`**Risks**\n${risks.map((r) => `- ${r}`).join("\n")}`);
  }

  const questions = (followUp.open_questions ?? []).filter(Boolean).slice(0, 6);
  if (questions.length > 0) {
    parts.push(`**Open questions**\n${questions.map((q) => `- ${q}`).join("\n")}`);
  }

  return {
    kind: "followup",
    title,
    subtitle: "Meeting notes and action items",
    backHref: opts?.backHref,
    backLabel: "Follow-up",
    objectId: followUp.meeting_id ?? undefined,
    context: followUp.meeting_id ? { kind: "meeting", meeting_id: followUp.meeting_id } : undefined,
    summaryMarkdown: parts.join("\n\n"),
    metadata,
    linkedRecords: followUp.linked_records ?? undefined,
    suggestedPrompts: [
      `Summarize overdue actions and owners from ${title}`,
      "Draft a follow-up note with deadlines for attendees",
      "Check current status of every order mentioned in these notes",
    ],
  };
}

export function recordPortPayload(input: {
  type: string;
  objectId: string;
  label: string;
  party?: string | null;
  subtitle?: string | null;
  backHref?: string;
  metadata?: AskPortMeta[];
  summaryMarkdown?: string;
  linkedRecords?: AskPortRecordRef[];
  suggestedPrompts?: string[];
  prefillPrompt?: string;
  autoSubmit?: boolean;
  matchQuery?: string;
}): AskPortInput {
  const humanType = humanizePortRecordType(input.type);
  const metadata: AskPortMeta[] = sanitizePortMetadata([
    { label: "Record type", value: humanType },
    ...(input.party ? [{ label: "Counterparty", value: input.party }] : []),
    ...(input.metadata ?? []),
  ]) ?? [];

  return {
    kind: "record",
    title: input.label || input.objectId,
    subtitle: input.subtitle ?? (input.party ? `${humanType} · ${input.party}` : humanType),
    backHref: input.backHref,
    backLabel: humanType,
    objectId: input.objectId,
    context: { kind: "record", object_type: input.type, object_id: input.objectId },
    summaryMarkdown: input.summaryMarkdown,
    metadata,
    linkedRecords: input.linkedRecords,
    suggestedPrompts: input.suggestedPrompts ?? [
      `Summarize current status and open blockers for ${input.label}`,
      `What recent messages and documents mention ${input.label}?`,
      `Are there any late lines or risks tied to ${input.label}?`,
    ],
    prefillPrompt: input.prefillPrompt,
    autoSubmit: input.autoSubmit,
    matchQuery: input.matchQuery,
  };
}

export interface InsightTileLike {
  id?: string;
  title: string;
  kind?: string;
  group?: string;
  about?: string | null;
  question?: string | null;
  sql?: string | null;
}

export interface InsightTileDataLike {
  headline?: string | null;
  about?: string | null;
  question?: string | null;
  value?: string | number | null;
  rows?: (string | null)[][] | Record<string, unknown>[];
  columns?: string[];
  row_count?: number;
  as_of?: string | null;
  sql?: string | null;
}

export function insightTilePortPayload(
  item: InsightTileLike,
  data?: InsightTileDataLike | null,
  opts?: {
    backHref?: string;
    prefillPrompt?: string;
    autoSubmit?: boolean;
    matchQuery?: string;
    priorTurns?: { question: string; answer: string }[];
  },
): AskPortInput {
  const question = data?.question ?? item.question ?? data?.about ?? item.about ?? null;
  const metadata: AskPortMeta[] = [];
  if (item.group) metadata.push({ label: "Group", value: item.group });
  else if (item.kind) metadata.push({ label: "Tile type", value: item.kind });
  if (question) metadata.push({ label: "Definition", value: question });
  if (data?.value !== null && data?.value !== undefined && String(data.value).trim()) {
    metadata.push({ label: "Current value", value: String(data.value) });
  }
  if (typeof data?.row_count === "number") {
    metadata.push({ label: "Total rows", value: String(data.row_count) });
  } else if (data?.rows) {
    metadata.push({ label: "Visible rows", value: String(data.rows.length) });
  }
  if (data?.as_of) {
    metadata.push({ label: "As of", value: data.as_of });
  }

  const summaryParts: string[] = [];
  if (data?.headline) summaryParts.push(data.headline);
  else if (data?.about && data.about !== question) summaryParts.push(data.about);
  if (data?.rows && data.rows.length > 0) {
    const first = data.rows[0];
    const rawSampleCols =
      data.columns && data.columns.length > 0
        ? data.columns
        : Array.isArray(first)
          ? first.map((_, idx) => `Col ${idx + 1}`)
          : Object.keys((first as Record<string, unknown>) ?? {});
    const sampleCols = rawSampleCols
      .map((name, idx) => ({ name, idx }))
      .filter(({ name }) => !/^(?:row_count|unread_cells)$/i.test(name.trim()))
      .slice(0, 5);
    const previewLines = data.rows.slice(0, 6).map((row) =>
      Array.isArray(row)
        ? sampleCols.map(({ name, idx }) => `${name}: ${row[idx] ?? "-"}`).join(" | ")
        : sampleCols.map(({ name }) => `${name}: ${(row as Record<string, unknown>)[name] ?? "-"}`).join(" | "),
    );
    summaryParts.push(`**Sample rows**\n${previewLines.map((l) => `- ${l}`).join("\n")}`);
  }
  if (opts?.priorTurns && opts.priorTurns.length > 0) {
    const threadText = opts.priorTurns
      .slice(-3)
      .map((t) => `Q: ${t.question}\nA: ${safeTrim(t.answer, 450) ?? ""}`)
      .join("\n\n");
    summaryParts.push(`**Prior thread**\n${threadText}`);
  }

  return {
    kind: "insight",
    title: item.title,
    subtitle: question || "Chart tile",
    backHref: opts?.backHref ?? "/insights",
    backLabel: "Charts",
    sql: (data?.sql ?? item.sql) ?? undefined,
    summaryMarkdown: summaryParts.join("\n\n"),
    metadata,
    suggestedPrompts: [
      `Break down "${item.title}" by supplier and month`,
      `What is driving changes in "${item.title}"?`,
      `Which specific orders sit behind "${item.title}"?`,
    ],
    prefillPrompt: opts?.prefillPrompt,
    autoSubmit: opts?.autoSubmit,
    matchQuery: opts?.matchQuery,
  };
}

export interface AssistItemLike {
  id: string;
  title?: string;
  subject?: string;
  kind?: string;
  status?: string;
  when?: string;
  who?: string;
  summary?: string;
  body?: string;
  draft?: string;
  source_ref?: string | null;
}

export function assistItemPortPayload(
  item: AssistItemLike,
  opts?: { isJob?: boolean; backHref?: string; objectId?: string; prefillPrompt?: string },
): AskPortInput {
  const title = cleanReadableText(item.title || item.subject || item.id);
  const metadata: AskPortMeta[] = [];
  if (item.kind) metadata.push({ label: "Category", value: item.kind });
  if (item.status) metadata.push({ label: "Status", value: item.status });
  if (item.who) metadata.push({ label: "Party", value: item.who });
  if (item.when) metadata.push({ label: "Time", value: item.when });

  const parts: string[] = [];
  if (item.summary) parts.push(item.summary.trim());
  if (item.draft) parts.push(`**Prepared draft**\n${item.draft.trim()}`);
  else if (item.body) parts.push(item.body.trim());

  return {
    kind: "assist",
    title,
    subtitle: opts?.isJob ? "Assist job" : "Prepared item",
    backHref: opts?.backHref ?? "/assist",
    backLabel: "Assist",
    objectId: opts?.objectId,
    context: opts?.isJob ? { kind: "autopilot", item_id: item.id } : { kind: "autopilot", item_id: item.id },
    summaryMarkdown: parts.join("\n\n"),
    metadata,
    suggestedPrompts: [
      `Verify every figure and date in "${title}" against live records`,
      `What context am I missing before acting on "${title}"?`,
      `Rewrite or sharpen this draft with supporting PO details`,
    ],
    prefillPrompt: opts?.prefillPrompt,
  };
}

export function documentPortPayload(doc: {
  title: string;
  kind?: string;
  handle?: string;
  subtitle?: string;
  backHref?: string;
  excerpt?: string;
  metadata?: AskPortMeta[];
  prefillPrompt?: string;
  autoSubmit?: boolean;
  matchQuery?: string;
}): AskPortInput {
  return {
    kind: "document",
    title: cleanReadableText(doc.title),
    subtitle: doc.subtitle ?? doc.kind ?? "Document",
    backHref: doc.backHref,
    backLabel: "Document",
    source: doc.handle,
    context: doc.handle ? { kind: "source", handle: doc.handle } : undefined,
    summaryMarkdown: doc.excerpt,
    metadata: doc.metadata,
    suggestedPrompts: [
      `Summarize key commitments, dates, and pricing in "${cleanReadableText(doc.title)}"`,
      `Cross-check "${cleanReadableText(doc.title)}" against open POs`,
      "List any obligations, exceptions, or renewal dates here",
    ],
    prefillPrompt: doc.prefillPrompt,
    autoSubmit: doc.autoSubmit,
    matchQuery: doc.matchQuery,
  };
}

function escapeMdCell(cell: string | null | undefined): string {
  if (cell === null || cell === undefined) return "";
  return String(cell).replace(/\|/g, "\\|").replace(/\r?\n/g, " ").trim();
}

export function tableToMarkdown(
  head: string[],
  rows: (string | null | undefined)[][],
  caption?: string | null,
): string {
  if (head.length === 0) return "";
  const lines: string[] = [];
  if (caption?.trim()) {
    lines.push(`**${caption.trim()}**`, "");
  }
  lines.push(`| ${head.map(escapeMdCell).join(" | ")} |`);
  lines.push(`| ${head.map(() => "---").join(" | ")} |`);
  for (const row of rows.slice(0, 100)) {
    lines.push(`| ${head.map((_, i) => escapeMdCell(row[i])).join(" | ")} |`);
  }
  if (rows.length > 100) {
    lines.push("", `Showing 100 of ${rows.length} rows.`);
  }
  return lines.join("\n");
}

export function answerToMarkdown(
  answer: Partial<Answer> | null | undefined,
  question?: string | null,
): string {
  if (!answer) return "";
  const blocks: string[] = [];
  const heading = (question || answer.question || "").trim();
  if (heading) {
    blocks.push(`## ${heading}`);
  }
  // an items block's place in the text (``[[items]]``): its groups written there as lists
  let mark = 0;
  const direct = answer.direct_answer
    ?.replace(/^[ \t]*\[\[items\]\][ \t]*$/gm, () => {
      const at = mark++;
      return (answer.work_items ?? [])
        .filter((g) => g.at === at)
        .map((g) => [`**${g.title}**`, ...(g.items ?? []).map((i) => `- ${[i.who, i.when].filter(Boolean).join(", ")}${i.who || i.when ? ": " : ""}${i.text}`)].join("\n"))
        .join("\n\n");
    })
    .trim();
  if (direct) {
    blocks.push(direct);
  } else {
    const facts = (answer.facts ?? [])
      .map((f) => f.text?.trim())
      .filter((t): t is string => Boolean(t));
    if (facts.length > 0) {
      blocks.push(facts.map((t) => `- ${t}`).join("\n"));
    }
  }

  for (const chart of answer.charts ?? []) {
    if (chart.title) {
      blocks.push(`### ${chart.title}`);
    }
    const labels = chart.labels ?? [];
    const series = chart.series ?? [];
    if (labels.length > 0 && series.length > 0) {
      const cols = [chart.x || "Category", ...series.map((s) => s.name)];
      const mdRows = labels.slice(0, 50).map((lbl, idx) => [
        lbl,
        ...series.map((s) => {
          const val = s.values?.[idx];
          return val === null || val === undefined ? "" : String(val);
        }),
      ]);
      blocks.push(tableToMarkdown(cols, mdRows));
    }
  }

  for (const cited of answer.cited ?? []) {
    if (cited.columns?.length && cited.rows?.length && !direct?.includes(`| ${cited.columns[0]}`)) {
      blocks.push(tableToMarkdown(cited.columns, cited.rows, cited.about));
    }
  }

  return blocks.filter(Boolean).join("\n\n").trim();
}
