"use client";

// A record's linked mail, Teams threads and recent activity, compact, on its Overview: the
// conversations first, then the other records it links to, then the last few changes. Read from
// the same link and change stores the Links and History tabs use; nothing here writes.
import Link from "next/link";
import { useEffect, useState } from "react";
import { ArrowUpRight, Mail, MessageSquareText, FileText, Clock3 } from "@/lib/icons";
import { getExplore, getHistory } from "@/lib/api";
import { formatDateTime, typeLabel } from "@/lib/format";
import type { ExploreNode, HistoryEntry } from "@/lib/types";
import { cleanSnippet } from "./comms/clean-message";
import { nodeHref } from "./link-explorer";

const TALK = /mail|email|message|teams|chat|thread|meeting|conversation/i;
// the order's own lines are on the page already
const SKIP = /line$/i;

function kindOf(n: ExploreNode): "mail" | "teams" | "record" {
  if (/teams|chat|channel/i.test(n.type)) return "teams";
  if (/mail|email|message/i.test(n.type)) return "mail";
  return "record";
}

function cleanNodeLabel(n: ExploreNode, k: "mail" | "teams" | "record"): string {
  const raw = (n.label ?? "").trim();
  const cleaned = cleanSnippet(raw, 120) || raw;
  if (k === "teams" && /^teams message(?:\s+naming\s+this\b.*)?$/i.test(cleaned)) {
    return "Teams thread";
  }
  if (k === "mail" && /^email message$/i.test(cleaned)) {
    return "(no subject)";
  }
  return cleaned;
}

function entryText(e: HistoryEntry): string {
  if (e.link) return `${e.kind === "link_removed" ? "Unlinked from" : "Linked to"} ${e.link.label}`;
  if (e.title) return e.title;
  const c = (e.changes ?? [])[0];
  return c ? `${c.label} changed` : e.kind === "first_recorded" ? "First recorded" : "Changed";
}

export function LinkedActivity({ type, id }: { type: string; id: string }) {
  const [nodes, setNodes] = useState<ExploreNode[] | null>(null);
  const [entries, setEntries] = useState<HistoryEntry[] | null>(null);
  useEffect(() => {
    const c = new AbortController();
    setNodes(null);
    setEntries(null);
    getExplore(type, id, c.signal).then(
      (x) => {
        const all = (x.groups ?? []).flatMap((g) => g.nodes ?? []).filter((n) => !SKIP.test(n.type));
        const seen = new Set<string>();
        const uniq = all.filter((n) => (seen.has(n.object_id) ? false : (seen.add(n.object_id), true)));
        uniq.sort((a, b) => Number(TALK.test(b.type)) - Number(TALK.test(a.type)) || Number(a.tier === "suggested") - Number(b.tier === "suggested"));
        setNodes(uniq.slice(0, 6));
      },
      () => !c.signal.aborted && setNodes([]),
    );
    // PurchaseOrder history is served asynchronously via /api/page/history (which returns 503 while
    // materializing) and already lives in its dedicated History tab; avoid eager 503s on Overview.
    if (type === "PurchaseOrder") {
      setEntries([]);
    } else {
      getHistory(type, id, null, c.signal).then(
        (h) => setEntries((h.entries ?? []).slice(0, 4)),
        () => !c.signal.aborted && setEntries([]),
      );
    }
    return () => c.abort();
  }, [type, id]);

  const talk = (nodes ?? []).filter((n) => kindOf(n) !== "record");
  const talkIds = new Set(talk.map((n) => n.object_id));
  const talkLabels = new Set(talk.map((n) => n.label.trim().toLowerCase()));
  // Never echo the exact same linked mail/Teams thread in both Conversations and Recent activity
  const dedupedEntries = (entries ?? []).filter((e) => {
    if (!e.link) return true;
    const linkLabel = (e.link.label ?? "").trim().toLowerCase();
    if (talkLabels.has(linkLabel)) return false;
    const linkId = (e.link as { object_id?: string }).object_id;
    if (linkId && talkIds.has(linkId)) return false;
    return true;
  });
  const loading = nodes === null || entries === null;
  return (
    <section aria-labelledby="linked-activity" data-testid="linked-activity" className="linked-activity">
      <div className="flex items-baseline justify-between gap-3">
        <h2 id="linked-activity" className="text-[13.5px] font-semibold text-fg">Conversations (Mail &amp; Teams) &amp; activity</h2>
        {!loading && <span className="text-[12px] tabular-nums text-muted">{talk.length ? `${talk.length} ${talk.length === 1 ? "conversation" : "conversations"}` : "No conversations linked yet"}</span>}
      </div>
      {loading ? (
        <div className="mt-3 space-y-2">{[0, 1, 2].map((k) => <div key={k} className="h-8 rounded-[8px] bg-[var(--w-well)]" />)}</div>
      ) : nodes!.length === 0 && dedupedEntries.length === 0 ? (
        <p className="mt-2 text-[13px] text-muted">No mail, Teams thread or change has been linked to this record yet. New ones appear here as they are read.</p>
      ) : (
        <div className="mt-2.5 grid gap-x-8 gap-y-3 md:grid-cols-2">
          <ul className="min-w-0" aria-label="Linked">
            {nodes!.map((n) => {
              const k = kindOf(n);
              const I = k === "mail" ? Mail : k === "teams" ? MessageSquareText : FileText;
              return (
                <li key={n.object_id}>
                  <Link href={nodeHref(n)} className="la-row group">
                    <I className="size-4 shrink-0 text-[var(--w-ink-3)]" strokeWidth={2} aria-hidden />
                    <span className="min-w-0 flex-1 truncate text-[13.5px] font-medium">{cleanNodeLabel(n, k)}</span>
                    <span className="shrink-0 text-[12px] text-muted">{k === "mail" ? "Email" : k === "teams" ? "Teams" : typeLabel(n.type)}</span>
                    <ArrowUpRight className="size-3.5 shrink-0 text-faint opacity-0 transition-opacity group-hover:opacity-100" aria-hidden />
                  </Link>
                </li>
              );
            })}
            {nodes!.length === 0 && <li className="py-1.5 text-[13px] text-muted">Nothing linked yet.</li>}
          </ul>
          <ol className="min-w-0" aria-label="Recent activity">
            {dedupedEntries.map((e, i) => (
              <li key={`${e.at}-${i}`} className="la-row">
                <Clock3 className="size-4 shrink-0 text-[var(--w-ink-3)]" strokeWidth={2} aria-hidden />
                <span className="min-w-0 flex-1 truncate text-[13.5px]">{entryText(e)}</span>
                <span className="shrink-0 text-[12px] tabular-nums text-muted">{formatDateTime(e.at)}</span>
              </li>
            ))}
            {dedupedEntries.length === 0 && <li className="la-row text-[13px] text-muted"><Clock3 className="size-4 shrink-0 text-[var(--w-ink-3)]" strokeWidth={2} aria-hidden />Activity appears here once the record changes.</li>}
          </ol>
        </div>
      )}
    </section>
  );
}
