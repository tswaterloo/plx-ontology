// Assist chain of custody as plain data: every step from the request to the result, what
// each step read (the query behind it, the records it opened) and what happened after, from
// what the server recorded on the job plus the steps run in this session.
import type { AssistJob, PreparedItem } from "@/lib/api";
import { TOOLS } from "../(main)/live";
import type { Step } from "./data";

export type Read = { label: string; failed: boolean; sql: string | null; legs: { part: string; sources: string[] }[] };
export type Entry = {
  key: string;
  kind: "asked" | "planned" | "found" | "missing" | "prepared" | "session" | "received" | "linked" | "memory" | "draft";
  title: string;
  when?: string | null;
  detail?: string | null;
  tone: "info" | "done" | "refused";
  reads?: Read[];
  records?: string[];
  queries?: string[]; // the searches this step ran (they lead back to files it found)
  href?: string;
};

const EXTRA_TOOL_LABELS: Record<string, string> = {
  "plx.read_document": "Read a document",
  "plx.read_web_link": "Read a web page",
  "plx.open": "Opened an original",
};

const SHORT_REF_RE = /^[a-z][a-z-]{1,30}:\/\/r\.[a-z2-7]{10}$/;

const sqlOf = (a: unknown) => (a && typeof a === "object" && "sql" in a ? String((a as { sql: unknown }).sql) : null);
const legsOf = (a: unknown) =>
  a && typeof a === "object" && "legs" in a ? (((a as { legs: { part?: string; sources?: string[] }[] }).legs ?? []).map((l) => ({ part: l.part ?? "", sources: l.sources ?? [] }))) : [];

function openedHandlesFromArgs(tool: string | undefined, args: unknown): string[] {
  if (!args || typeof args !== "object") return [];
  const rec = args as Record<string, unknown>;
  const out: string[] = [];
  const push = (val: unknown) => {
    if (typeof val !== "string") return;
    const s = val.trim();
    if (!s || SHORT_REF_RE.test(s)) return;
    if (!out.includes(s)) out.push(s);
  };
  if (tool === "plx.open" || tool === "plx.read_document") {
    push(rec.citation);
    push(rec.handle);
    push(rec.file_handle);
    if (Array.isArray(rec.citations)) {
      for (const c of rec.citations) push(c);
    }
  } else if (tool === "plx.read_web_link") {
    push(rec.url);
  }
  return out;
}

function mergeRecords(opened: string[], planned: string[] | undefined): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  for (const h of [...opened, ...(planned ?? [])]) {
    const clean = typeof h === "string" ? h.trim() : "";
    if (!clean || SHORT_REF_RE.test(clean) || seen.has(clean)) continue;
    seen.add(clean);
    out.push(clean);
  }
  return out;
}

export function jobTrail(job: AssistJob, extra: Step[] = []): Entry[] {
  const out: Entry[] = [{ key: "asked", kind: "asked", title: "Asked", when: job.requested_at, detail: job.text, tone: "info" }];
  for (const p of job.pieces) {
    const openedRecords = p.tool_reads.flatMap((r) => (r.failed ? [] : openedHandlesFromArgs(r.tool, r.arguments)));
    out.push({
      key: `plan${p.n}`, kind: "planned", title: p.title, tone: "info",
      reads: p.tool_reads.map((r) => ({
        label: TOOLS[r.tool ?? ""] ?? EXTRA_TOOL_LABELS[r.tool ?? ""] ?? "Used a tool",
        failed: !!r.failed,
        sql: sqlOf(r.arguments),
        legs: legsOf(r.arguments),
      })),
      records: mergeRecords(openedRecords, p.planned_records),
      queries: p.tool_reads.filter((r) => r.tool === "plx.search").map((r) => String((r.arguments as { query?: unknown })?.query ?? "")).filter(Boolean),
    });
  }
  out.push({ key: "found", kind: "found", title: "Found", detail: job.found || "Nothing recorded.", tone: "done" });
  if (job.not_found) out.push({ key: "missing", kind: "missing", title: "Not found", detail: job.not_found, tone: "refused" });
  for (const p of job.pieces) {
    const ids = Object.values(p.prepared_ids ?? {});
    out.push({
      key: `prep${p.n}`, kind: "prepared", title: `Prepared: ${p.title}`, tone: p.decision ? "done" : "info",
      detail: [p.status === "prepared" ? "Ready for you" : p.status === "outdated" ? "Out of date: a record it cites changed" : p.status, p.decision ? `${p.decision} by you` : "waiting for your decision", ids.length ? `change ${ids.join(", ")}` : ""].filter(Boolean).join("; "),
    });
  }
  extra.forEach((s, i) => out.push({ key: `s${i}`, kind: "session", title: s.what, when: null, detail: `${s.at}, ${s.who}${s.detail ? `: ${s.detail}` : ""}`, tone: s.tone ?? "info" }));
  return out;
}

type ExtraItemFields = {
  used_for_draft?: {
    memory?: { text?: string | null }[];
    related?: { text?: string | null }[];
  } | null;
  external_url?: string | null;
  external_label?: string | null;
  source_handle?: string | null;
  evidence?: { handle?: string; title?: string; external_url?: string | null; external_label?: string | null }[];
};

export function itemTrail(item: PreparedItem, extra: Step[] = []): Entry[] {
  const ext = item as PreparedItem & ExtraItemFields;
  const used = ext.used_for_draft;
  const channelLabel =
    item.channel === "teams"
      ? "Teams"
      : item.channel === "system"
        ? "system event"
        : "mail";
  const out: Entry[] = [
    {
      key: "rx",
      kind: "received",
      title: "Received",
      when: item.created_at,
      detail: item.sender ? `From ${item.sender} by ${channelLabel}` : `Received via ${channelLabel}`,
      tone: "info",
      records:
        ext.source_handle && !SHORT_REF_RE.test(ext.source_handle)
          ? [ext.source_handle]
          : undefined,
    },
  ];
  const seenHrefs = new Set<string>();
  const addLink = (href: string | null | undefined, label: string) => {
    const clean = typeof href === "string" ? href.trim() : "";
    if (!clean || seenHrefs.has(clean)) return;
    seenHrefs.add(clean);
    out.push({ key: `link:${clean}`, kind: "linked", title: label, href: clean, tone: "info" });
  };
  if (ext.external_url) {
    addLink(ext.external_url, ext.external_label || "Open original");
  }
  for (const l of item.links ?? []) {
    addLink(l.href, l.label);
  }
  const evRecords: string[] = [];
  for (const ev of ext.evidence ?? []) {
    if (ev.external_url) {
      addLink(ev.external_url, ev.external_label || ev.title || "Open original");
    }
    if (ev.handle && !SHORT_REF_RE.test(ev.handle) && !evRecords.includes(ev.handle)) {
      evRecords.push(ev.handle);
    }
  }
  if (evRecords.length > 0) {
    out.push({
      key: "evidence-sources",
      kind: "found",
      title: "Sources consulted",
      records: evRecords,
      tone: "done",
    });
  }
  // only what changed the draft (``memory``): entries the preparer merely read for it
  // (``related``) are not preferences the draft was written with (12-02: "I prefer answers with
  // the PO number first" under a Teams reply about encryption documents)
  const memoryLines = (used?.memory ?? []).map((m) => m.text).filter((t): t is string => Boolean(t && t.trim()));
  if (memoryLines.length > 0) {
    out.push({
      key: "mem",
      kind: "memory",
      title: "Drafted with your preferences",
      detail: memoryLines.slice(0, 6).join("\n"),
      tone: "info",
    });
  }
  if (item.body) out.push({ key: "draft", kind: "draft", title: "Reply drafted by Assist", detail: "Waiting for your decision", tone: "info" });
  extra.forEach((s, i) => out.push({ key: `s${i}`, kind: "session", title: s.what, detail: `${s.at}, ${s.who}${s.detail ? `: ${s.detail}` : ""}`, tone: s.tone ?? "info" }));
  return out;
}
