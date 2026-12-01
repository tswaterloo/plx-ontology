"use client";

import { BellRing, Bookmark, Bot, Eye, FileText, Mail, MessageCircle, Pin, StickyNote, type LucideIcon } from "@/lib/icons";
import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { realName } from "@/lib/actions";
import { getWorkThread, organiseWorkThread } from "@/lib/api";
import { stripPortedContextPrefix } from "@/lib/ask-port";
import { clockET, formatDateTime, objectHref, recordLabel, typeLabel } from "@/lib/format";
import type { WorkLogEvent, WorkLogKind } from "@/lib/types";
import { ShowAll } from "./show-all";
import { stripFocusPrefix } from "./answer-format";

export const KIND_ICON: Record<WorkLogKind, LucideIcon> = {
  ask: MessageCircle,
  alert: BellRing,
  autopilot: Bot,
  action: Mail,
  write: FileText,
  watch: Eye,
  note: StickyNote,
  save: Bookmark,
};

export const KIND_LABEL: Record<WorkLogKind, string> = {
  ask: "Ask",
  alert: "Alerts",
  autopilot: "Assist",
  action: "Messages and tasks",
  write: "Approvals",
  watch: "Watching",
  note: "Notes",
  save: "Saved",
};

const VERB: Record<string, string> = {
  asked: "Asked",
  failed: "Asked, no answer",
  seen: "Read",
  dismissed: "Dismissed",
  snoozed: "Snoozed",
  reopened: "Put back",
  rated: "Rated",
  prepared: "Prepared",
  edited: "Edited",
  accepted: "Approved",
  rejected: "Rejected",
  sent: "Sent",
  replied: "Replied",
  forwarded: "Forwarded",
  messaged: "Messaged",
  follow_up: "Follow-up set",
  done: "Done",
  assigned: "Assigned",
  approved: "Approved",
  executed: "Ran",
  followed: "Watching",
  unfollowed: "Stopped watching",
  rule_added: "Alert rule added",
  rule_removed: "Alert rule removed",
  noted: "Note",
  saved: "Saved",
  unsaved: "Unsaved",
};

/** Where "Continue" takes you (the server's WorkLogThread.resume says the same). */
export function continueHref(thread: string): string {
  const [scheme, ...rest] = thread.split(":");
  const ref = rest.join(":");
  switch (scheme) {
    case "ask":
      return `/ask?c=${encodeURIComponent(ref)}`;
    case "autopilot":
      return `/assist?item=${encodeURIComponent(ref)}`;
    case "write":
      return "/my-work";
    case "record": {
      // a note left on a general page (Team, Late orders) resumes on that page, as the server does
      if (ref.startsWith("page/")) {
        const path = ref.slice("page/".length).replace(/^\/+/, "");
        return /^[A-Za-z0-9._~-]+(?:\/[A-Za-z0-9._~-]+)*$/.test(path) && !path.split("/").some((seg) => seg === "." || seg === "..") ? `/${path}` : "/work-log";
      }
      const at = ref.indexOf("/");
      const type = ref.slice(0, at);
      return at > 0 && !["note", "saved", "rule", "watch"].includes(type) ? objectHref(type, ref.slice(at + 1)) : "/work-log";
    }
    default:
      return "/";
  }
}

/** A record's name when the log kept none: its number in words ("PO 90455"), never its key ("PurchaseOrder:demo:90455"). */
export function recordName(r: { object_id: string; type?: string | null; label?: string | null }): string {
  const type = r.type ?? r.object_id.split(":", 1)[0];
  const norm = (s: string) => s.replace(/\bmcapproval\b/gi, "Mission Control approval");
  if (r.label && r.label !== r.object_id) return norm(recordLabel(type, r.label));
  const tail = r.object_id.split(":").pop() || "";
  // a key with a structured tail ({"no": ...}) names nothing a person reads: its kind says what it is
  return norm(tail && /^[\w .-]{1,40}$/.test(tail) ? recordLabel(type, tail) : typeLabel(type));
}
const timeOf = (iso: string) => clockET(new Date(iso));

/** A sent message's follow-through, in words. */
export function LoopLine({ e }: { e: WorkLogEvent }) {
  const loop = e.loop;
  if (!loop) return null;
  if (loop.state === "answered") return <span className="text-[color:var(--ok)]">They replied{loop.answered_at ? ` ${formatDateTime(loop.answered_at)}` : ""}</span>;
  if (loop.state === "closed") return <span className="text-muted">Closed</span>;
  // API-007: mail from a recipient outside the sent message's thread may be the reply; never counted as one
  const maybe = loop.possible_reply_at ? (
    <span className="text-muted"> Mail from them arrived {formatDateTime(loop.possible_reply_at)} outside the thread; check whether it answers.</span>
  ) : null;
  if (loop.state === "overdue")
    return (
      <span className="text-[color:var(--late)]">
        {loop.nudge}
        {loop.follow_up && (
          <>
            {" "}
            <Link prefetch={false} href={`/ask?q=${encodeURIComponent(loop.follow_up)}`} className="font-medium text-[color:var(--accent)] hover:underline">
              Draft a follow-up
            </Link>
          </>
        )}
        {maybe}
      </span>
    );
  return <span className="text-muted">Waiting for a reply{loop.due ? ` until ${formatDateTime(loop.due)}` : ""}{maybe}</span>;
}

/** A dry-run action (nothing went out) is logged as "prepared"; never read it as sent. */
export function verbLabel(e: Pick<WorkLogEvent, "kind" | "verb">): string {
  if (e.kind === "action" && e.verb === "prepared") return "Prepared (not sent)";
  return VERB[e.verb] ?? e.verb;
}

const SYSTEM_READER: Record<string, string> = {
  mcapproval: "Mission Control",
  mc_approval: "Mission Control",
  mc: "Mission Control",
  sp_upload: "SharePoint",
  bc_write: "Business Central",
  planner_write: "Planner",
};

function trimCleanBoundary(s: string): string {
  // Server sometimes hard-truncates activity titles mid-word (e.g. "...Setup p" or "...for your con...").
  const hadEllipsis = /(?:\.{3}|\u2026)\s*$/.test(s);
  let body = s.replace(/(?:\.{3}|\u2026)+\s*$/, "").trim();
  // Repair known truncated "for your con..." / "prepared for your confirm"
  body = body
    .replace(/\bprepared for your con(?:f(?:i(?:r(?:m(?:ation)?)?)?)?)?\.?$/i, "ready for your confirmation")
    .replace(/\bfor your confirm\.?$/i, "for your confirmation");
  if (hadEllipsis) {
    // If the final word looks clipped (short trailing fragment after a space), drop that partial word cleanly.
    const clipped = /^(.+\S)\s+[a-z]{1,4}$/.exec(body);
    if (clipped && !/\b(?:in|on|at|to|by|of|or|as|up|no|go|do|be|we|me|us|it|is|so|if|an|po|so|qc|qa|ar|ap|bc|id|ok)$/i.test(body.split(/\s+/).pop() || "")) {
      body = clipped[1].replace(/[,:;(\/-]+$/, "").trim();
    }
    return `${body}...`;
  }
  // Also catch server hard-cut mid-word without ellipsis when length >= 76 and ends with a 1-2 char dangling fragment.
  if (body.length >= 76) {
    const dangling = /^(.+\S)\s+[a-z]{1,2}$/.exec(body);
    if (dangling) {
      const tail = body.split(/\s+/).pop() || "";
      if (!/^(?:in|on|at|to|by|of|or|as|up|no|ok|po|so|qc|qa|ar|ap|bc|id)$/i.test(tail)) {
        return `${dangling[1].replace(/[,:;(\/-]+$/, "").trim()}...`;
      }
    }
  }
  return body;
}

/** Strip redundant machine prefixes ("Approval to decide: Approval requested for TASK-1234: ..."),
 *  leaked Focus prefixes, sanitizer "[removed]" noise, raw 20+ char hex hashes, stripped-SHA
 *  grammar holes ("at head . ready", "at final green head —", "at head fix"), and mid-word
 *  server truncations so every log row scans cleanly. */
export function cleanWorkTitle(raw: string): { code: string | null; title: string } {
  let s = stripPortedContextPrefix(raw).cleanQuestion.trim();
  s = stripFocusPrefix(s).text;
  s = s.replace(/\s*\[removed\]\s*/gi, " ");
  // Strip raw 20+ char hex hashes (e.g. "1c75b60b1e94fd4a01c392e3") and explicit commit SHAs
  // along with any leading "at" preposition so stripped SHAs never leave dangling "at." / "at,".
  const beforeSha = s;
  s = s.replace(/\s*\bat\s+(?:the\s+)?(?:commit|sha|head)\s+[0-9a-f]{7,40}\b/gi, "");
  s = s.replace(/\s*\bat\s+(?=[0-9a-f]*\d)[0-9a-f]{7,40}\b/gi, "");
  s = s.replace(/\b(?:commit|sha|head)\s+[0-9a-f]{7,40}\b/gi, "");
  s = s.replace(/\b[0-9a-f]{20,64}\b/gi, "");
  const strippedSha = s !== beforeSha;
  // Repair grammar holes left after stripped SHAs ("at head . ready", "at final green head — all 39...", "at head fix").
  s = s.replace(/\s*\bat\s+final\s+green\s+head\b\s*(?:[\u2014\u2013\-:]+\s*)?/gi, " after final green build: ");
  s = s.replace(/\s*\bat\s+head\s+fix\b/gi, " fix");
  s = s.replace(/\s*\bat\s+(?:the\s+)?head\b(?:\s*[.,;:\u2014\u2013\-]*)/gi, " ");
  // Clean dangling "at." / "at," left when a trailing git SHA was stripped upstream or above.
  s = s.replace(/\)\s+at(?=\s*[.,;:]|\s*$)/gi, ")");
  if (strippedSha) {
    s = s.replace(/\s+\bat(?=\s*[.,;:]|\s*$)/gi, "");
  }
  // Normalize em/en dashes and stray spacing/punctuation left by stripped tokens.
  s = s.replace(/\s*[\u2014\u2013]\s*/g, ": ");
  s = s.replace(/\s+([.,;:])/g, "$1");
  s = s.replace(/([.,;:])\s*[.,;:]+/g, "$1");
  s = s.replace(/\s{2,}/g, " ").replace(/^[:;,\s]+/, "").trim();
  s = s.replace(/^Approval to decide:\s*/i, "");
  s = s.replace(/^Approval requested for\s*/i, "");
  s = trimCleanBoundary(s);
  // Capitalize first letter after a sentence-ending period (e.g. ". ready" -> ". Ready").
  s = s.replace(/(\.\s+)([a-z])/g, (_, sep: string, ch: string) => `${sep}${ch.toUpperCase()}`);
  const m = /^(TASK-\d+|PO[-\s]?\d+|SO[-\s]?\d+)\s*[:\-–]\s*(.+)$/i.exec(s);
  if (m) return { code: m[1].toUpperCase(), title: m[2].trim() };
  return { code: null, title: s };
}

export function cleanReaderName(name?: string | null): string | null {
  const raw = (name ?? "").trim();
  if (!raw) return null;
  const key = raw.toLowerCase().replace(/[^a-z0-9_]+/g, "");
  return SYSTEM_READER[key] ?? raw;
}

export function WorkLogRow({ e, onChanged, showWho, repeatCount = 1 }: { e: WorkLogEvent; onChanged?: () => void; showWho?: boolean; repeatCount?: number }) {
  const Icon = KIND_ICON[e.kind] ?? FileText;
  const people = e.people ?? [];
  const [busy, setBusy] = useState(false);
  const act = async (body: Parameters<typeof organiseWorkThread>[1]) => {
    setBusy(true);
    try {
      await organiseWorkThread(e.thread, body);
      onChanged?.();
    } finally {
      setBusy(false);
    }
  };
  const rawTitle = realName(e.thread_name) ?? realName(e.title) ?? (e.kind === "action" ? "Email with no subject" : e.title);
  const { code, title } = cleanWorkTitle(rawTitle);
  const who = showWho ? cleanReaderName(e.reader_name) : null;
  const kindWord =
    e.verb === "unsaved"
      ? null
      : e.kind === "action" && e.verb === "prepared"
        ? "Not sent"
        : (KIND_LABEL[e.kind] ?? e.kind);
  return (
    <li className="cv-auto cv-row group grid min-w-0 grid-cols-[36px_minmax(0,1fr)_auto] items-center gap-x-3.5 overflow-hidden rounded-[10px] px-3.5 py-3 transition-colors hover:bg-hover" data-testid="work-log-row">
      <span className="flex size-9 shrink-0 items-center justify-center rounded-[10px] bg-surface-2 text-[color:var(--accent)]" aria-hidden>
        <Icon className="size-4" strokeWidth={1.9} />
      </span>
      <div className="min-w-0 overflow-hidden">
        <div className="flex min-w-0 flex-wrap items-baseline gap-2 text-[14px] leading-5">
          {code && (
            <span className="shrink-0 rounded bg-surface-2 px-1.5 py-0.5 font-mono text-[11px] font-medium text-muted">
              {code}
            </span>
          )}
          <span className="min-w-0 flex-1 break-words [overflow-wrap:anywhere]">
            <span className="font-normal text-muted">{verbLabel(e)}: </span>
            <span className="break-words [overflow-wrap:anywhere] font-medium text-fg">{title}</span>
          </span>
          {repeatCount > 1 && (
            <span className="shrink-0 rounded bg-surface-2 px-1.5 py-0.5 text-[11px] font-medium tabular-nums text-muted" title={`Repeated ${repeatCount} times`}>
              ×{repeatCount}
            </span>
          )}
          {e.pinned && <Pin className="size-3 shrink-0 text-accent" aria-label="Pinned" />}
        </div>
        <div className="mt-1 flex flex-wrap items-center gap-x-2 text-[12px] leading-4 text-muted">
          {kindWord && <span>{kindWord}</span>}
          {who && (
            <>
              {kindWord && <span aria-hidden>·</span>}
              <span>{who}</span>
            </>
          )}
          <ShowAll items={(e.records ?? []).filter((r) => r.type || (r.label && r.label !== r.object_id))} first={3} noun="records">
            {(r) =>
              r.type ? (
                <Link href={objectHref(r.type, r.object_id)} className="text-accent hover:underline">
                  {recordName(r)}
                </Link>
              ) : (
                <span>{recordName(r)}</span>
              )
            }
          </ShowAll>
          {people.length > 0 && <span>· {people.slice(0, 2).join(", ")}{people.length > 2 ? ` +${people.length - 2}` : ""}</span>}
          {e.case_id && <span>· Case {e.case_id}</span>}
          <LoopLine e={e} />
        </div>
      </div>
      <div className="flex shrink-0 items-center gap-2 text-[12px] leading-4 text-muted">
        <span className="tabular-nums text-faint">{timeOf(e.at)}</span>
        {e.mine && (
          <>
            <button type="button" disabled={busy} onClick={() => act({ pinned: !e.pinned })} className="inline-flex h-7 cursor-pointer items-center rounded-md px-2 text-[12px] font-medium text-muted transition-colors hover:bg-surface-2 hover:text-fg disabled:opacity-60">
              {e.pinned ? "Unpin" : "Pin"}
            </button>
            {e.loop && (e.loop.state === "waiting" || e.loop.state === "overdue") && (
              <button type="button" disabled={busy} onClick={() => act({ closed: true })} className="inline-flex h-7 cursor-pointer items-center rounded-md px-2 text-[12px] font-medium text-muted transition-colors hover:bg-surface-2 hover:text-fg disabled:opacity-60">
                Close
              </button>
            )}
            <Link href={continueHref(e.thread)} className="inline-flex h-7 items-center rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-surface">
              Continue
            </Link>
          </>
        )}
      </div>
    </li>
  );
}

/** "Continue": what you already did on this thread and on its records, from your work log. */
export function ThreadContext({ thread, title }: { thread: string; title: string }) {
  const [t, setT] = useState<Awaited<ReturnType<typeof getWorkThread>> | null>(null);
  const load = useCallback(() => {
    const c = new AbortController();
    getWorkThread(thread, c.signal)
      .then(setT)
      .catch(() => setT(null));
    return () => c.abort();
  }, [thread]);
  useEffect(() => load(), [load]);
  if (!t) return null;
  const rows = [...t.events, ...(t.related ?? [])];
  return (
    <section aria-label={title} className="mb-5 rounded-[3px] bg-list py-2" data-testid="thread-context">
      <h2 className="px-4 pb-1 text-[12px] font-medium text-muted">{t.name ? `${title}: ${t.name}` : title}</h2>
      <ul>
        {rows.map((e) => (
          <WorkLogRow key={e.seq} e={e} onChanged={load} />
        ))}
      </ul>
    </section>
  );
}
