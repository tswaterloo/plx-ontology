// Vince's chain of custody as plain data: every step from the request to the result, what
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

const sqlOf = (a: unknown) => (a && typeof a === "object" && "sql" in a ? String((a as { sql: unknown }).sql) : null);
const legsOf = (a: unknown) =>
  a && typeof a === "object" && "legs" in a ? (((a as { legs: { part?: string; sources?: string[] }[] }).legs ?? []).map((l) => ({ part: l.part ?? "", sources: l.sources ?? [] }))) : [];

export function jobTrail(job: AssistJob, extra: Step[] = []): Entry[] {
  const out: Entry[] = [{ key: "asked", kind: "asked", title: "Asked", when: job.requested_at, detail: job.text, tone: "info" }];
  for (const p of job.pieces) {
    out.push({
      key: `plan${p.n}`, kind: "planned", title: p.title, tone: "info",
      reads: p.tool_reads.map((r) => ({ label: TOOLS[r.tool ?? ""] ?? "Used a tool", failed: !!r.failed, sql: sqlOf(r.arguments), legs: legsOf(r.arguments) })),
      records: p.planned_records,
      queries: p.tool_reads.filter((r) => r.tool === "plx.search").map((r) => String((r.arguments as { query?: unknown })?.query ?? "")).filter(Boolean),
    });
  }
  out.push({ key: "found", kind: "found", title: "Found", detail: job.found || "Nothing recorded.", tone: "done" });
  if (job.not_found) out.push({ key: "missing", kind: "missing", title: "Not found", detail: job.not_found, tone: "refused" });
  for (const p of job.pieces) {
    const ids = Object.values(p.prepared_ids ?? {});
    out.push({
      key: `prep${p.n}`, kind: "prepared", title: `Prepared: ${p.title}`, tone: p.decision ? "done" : "info",
      detail: [p.status === "prepared" ? "Ready for you" : p.status, p.decision ? `${p.decision} by you` : "waiting for your decision", ids.length ? `change ${ids.join(", ")}` : ""].filter(Boolean).join("; "),
    });
  }
  extra.forEach((s, i) => out.push({ key: `s${i}`, kind: "session", title: s.what, when: null, detail: `${s.at}, ${s.who}${s.detail ? `: ${s.detail}` : ""}`, tone: s.tone ?? "info" }));
  return out;
}

export function itemTrail(item: PreparedItem, extra: Step[] = []): Entry[] {
  const used = (item as { used_for_draft?: { related?: { text: string }[] } | null }).used_for_draft;
  const out: Entry[] = [{ key: "rx", kind: "received", title: "Received", when: item.created_at, detail: `From ${item.sender} by ${item.channel === "teams" ? "Teams" : "mail"}`, tone: "info" }];
  for (const l of item.links ?? []) out.push({ key: l.href, kind: "linked", title: l.label, href: l.href, tone: "info" });
  if (used?.related?.length) out.push({ key: "mem", kind: "memory", title: "Drafted with your preferences", detail: used.related.slice(0, 4).map((r) => r.text).join("\n"), tone: "info" });
  if (item.body) out.push({ key: "draft", kind: "draft", title: "Reply drafted by Assist", detail: "Waiting for your decision", tone: "info" });
  extra.forEach((s, i) => out.push({ key: `s${i}`, kind: "session", title: s.what, detail: `${s.at}, ${s.who}${s.detail ? `: ${s.detail}` : ""}`, tone: s.tone ?? "info" }));
  return out;
}
