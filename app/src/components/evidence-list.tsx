"use client";

import { ArrowUpRight } from "@/lib/icons";
import Link from "next/link";
import { useMemo, useState } from "react";
import { useW } from "@/app/(w)/shell";
import { cn } from "@/lib/cn";
import { isSavedRowHandle } from "@/lib/saved-row";
import { formatDate, safeHref } from "@/lib/format";
import type { EvidenceItem, Source } from "@/lib/types";
import { EvidenceDrawer } from "./source-chip";
import { exactRecordHref, extractRecordIdentity, isGenericRecordTitle } from "./source-view-helpers";
import { SystemCode } from "./ui/glyphs";
import { cleanSenderName } from "./comms/clean-message";

const SYSTEM_GROUP_LABEL: Record<string, string> = {
  Email: "Outlook",
  Teams: "Teams",
  File: "SharePoint",
  Calendar: "Calendar",
  BC: "Business Central",
  MC: "Mission Control",
  Portal: "Portal",
  Sage: "Sage 300",
  FileMaker: "FileMaker",
  Planner: "Planner",
};

export function isSavedQueryRow(item: EvidenceItem): boolean {
  return isSavedRowHandle(item.handle);
}

export function groupLabelFor(item: EvidenceItem): string {
  if (isSavedQueryRow(item)) return item.kind;
  if (item.handle.startsWith("sql://")) return "In-app calculation";
  if (item.external_label) {
    if (item.external_label.includes("OneDrive")) return "OneDrive";
    if (item.external_label.includes("SharePoint")) return "SharePoint";
    if (item.external_label.includes("Outlook Calendar")) return "Calendar";
    if (item.external_label.includes("Outlook")) return "Outlook";
    if (item.external_label.includes("Teams")) return "Teams";
    if (item.external_label.includes("Business Central")) return "Business Central";
    if (item.external_label.includes("Portal")) return "Portal";
    if (item.external_label.includes("Mission Control")) return "Mission Control";
    if (item.external_label.includes("Planner")) return "Planner";
  }
  if (item.handle.startsWith("https://")) return "Web";
  return SYSTEM_GROUP_LABEL[item.system] ?? item.system;
}

/** True when `no_link` is the standard captured-mailbox copy disclaimer rather than a bespoke note. */
export function isCapturedCopyNote(note: string | null | undefined): boolean {
  if (!note) return false;
  return /^(?:copy from\b|this copy is in another person'?s mailbox)/i.test(note.trim())
    || /\b(?:not in your mailbox|opens here as captured|another person'?s mailbox)\b/i.test(note);
}

export function defaultExternalLabel(item: EvidenceItem): string {
  if (item.external_label) return item.external_label;
  if (item.system === "Email") return "Open in Outlook";
  if (item.system === "Teams") return "Open in Teams";
  if (item.system === "Calendar") return "Open in Outlook Calendar";
  if (item.system === "BC") return "Open in Business Central";
  if (item.system === "Portal") return "Open in Portal";
  if (item.system === "MC") return "Open in Mission Control";
  if (item.system === "Planner") return "Open in Planner";
  if (item.handle.startsWith("https://")) return "Open link";
  if (item.system === "File") return "Open in SharePoint";
  return "Open original";
}

function formatWhen(raw: string | null | undefined): string {
  if (!raw) return "";
  const trimmed = raw.trim();
  if (!trimmed) return "";
  if (/^\d{4}-\d{2}-\d{2}/.test(trimmed)) {
    return formatDate(trimmed, { short: true });
  }
  return trimmed;
}

/** Strip quoted email reply-header noise ("On Wed, ... wrote:", "From: ...", "Sent: ...") so snippets show real message text. */
export function cleanEvidenceExcerpt(raw: string | null | undefined): string {
  if (!raw) return "";
  let s = raw.replace(/\r\n?/g, "\n").trim();
  if (!s) return "";
  // Strip repeated leading email header blocks / reply separators
  for (let pass = 0; pass < 4; pass++) {
    const before = s;
    s = s
      .replace(/^(?:[-_]{3,}\s*Original Message\s*[-_]{3,}|_{6,}|-{6,})\s*/i, "")
      .replace(/^On\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[^\n]{0,160}?\bwrote:\s*/i, "")
      .replace(/^On\s+\d{1,2}\/\d{1,2}\/\d{2,4}[^\n]{0,120}?\bwrote:\s*/i, "")
      .replace(/^(?:(?:From|Sent|Date|To|Cc|Bcc|Subject)\s*:\s*[^\n]*(?:\n|$))+/i, "")
      .replace(/^(?:From|Sent|Date|To|Cc|Bcc|Subject)\s*:\s*.*?(?=(?:\s+(?:Hi|Hello|Dear|Good|Thanks|Thank|Please|We|I|Attached|Per|FYI|Confirming|Following)\b|\n))/i, "")
      .trim();
    if (s === before) break;
  }
  // Also strip inline reply-header blocks mid-excerpt ("... Sent: Tuesday, ... From: ... To: ... Subject: ...")
  s = s
    .replace(/\s+(?:From|Sent|To|Cc|Subject)\s*:\s*[^\n]{0,140}(?=\s+(?:From|Sent|To|Cc|Subject)\s*:|$)/gi, " ")
    .replace(/\s+On\s+(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)[^\n]{0,160}?\bwrote:\s*/gi, " ")
    .replace(/\s+/g, " ")
    .trim();
  // Drop excerpts that are purely a residual header label with no body
  if (/^(?:From|Sent|Date|To|Cc|Subject)\s*:/i.test(s) && s.length < 140) return "";
  return s;
}

const ISO_DAY_RE = /^(\d{4})-(\d{2})-(\d{2})(?:[T ]00:00(?::00)?(?:\.0+)?Z?)?$/;
const DECIMAL_RE = /^-?\d+\.\d+$/;
/** Values said from a row whose sheet header was not kept with it (answers before 12-05). */
const BARE_VALUES_MOST = 4;

/** One spreadsheet or table row as text a person reads ("5099056 · 16 Jul 2025 · 2,775.50 ·
 * Sidia Braless fragrance oil"): its cells in order, the row marker ("r5") and empty cells
 * dropped, whole days as dates, decimals with thousands. Never guesses a column's meaning;
 * text that is not a row stays as it was. */
export function readableExcerpt(text: string): string {
  const s = text.trim();
  if ((s.match(/\s\|(?=\s)/g) ?? []).length < 3) return s;   // a row is at least four cells
  const cells = s.split(/\s*\|\s*/);
  const out: string[] = [];
  cells.forEach((raw, i) => {
    const c = raw.trim();
    if (!c || (i === 0 && /^r\d+$/i.test(c))) return;
    const day = ISO_DAY_RE.exec(c);
    if (day) {
      out.push(formatDate(`${day[1]}-${day[2]}-${day[3]}`));
      return;
    }
    if (DECIMAL_RE.test(c)) {
      const n = Number(c);
      out.push(Number.isFinite(n) ? n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: Math.max(2, c.split(".")[1].length) }) : c);
      return;
    }
    out.push(c);
  });
  // no header to name them: a few values, not a run of them (the row opens whole)
  return out.slice(0, BARE_VALUES_MOST).join(" · ") + (out.length > BARE_VALUES_MOST ? " …" : "");
}

/** Why an item is listed, as a person needs it: how many other copies hold the same passage
 * is the reader's bookkeeping, not the person's. */
function whyOf(item: EvidenceItem): string {
  return (item.why ?? "").replace(/;\s*the same passage is in \d+ other cop(?:y|ies)\.?/i, "").trim();
}

export function cleanEvidenceTitle(item: EvidenceItem): string {
  const raw = (item.title ?? "").trim();
  const identity = extractRecordIdentity({
    handle: item.handle,
    system: item.system,
    label: item.kind,
    title: raw,
    who: item.who,
  });
  if (!isGenericRecordTitle(raw) && !raw.includes("|")) {
    return raw;
  }
  return identity.title || raw || item.kind || groupLabelFor(item);
}

export function resolveInternalRecordTarget(
  item: Pick<EvidenceItem, "handle" | "open_url">,
  internalRouteHref: string | null,
  exactHref: string | null,
): { handle: string; page: string } | null {
  const tryHref = (href: string | null): { handle: string; page: string } | null => {
    if (!href) return null;
    const objMatch = /^\/object\/([^/?#]+)\/([^/?#]+)/.exec(href);
    if (objMatch) {
      try {
        return { handle: decodeURIComponent(objMatch[2]), page: href };
      } catch {
        return { handle: objMatch[2], page: href };
      }
    }
    const isOrderOrAccount = /^\/(?:order|account)(?:\?|$)/.test(href);
    const isPoRoute = /^\/po\/[^/?#]+/.test(href);
    if (isOrderOrAccount || isPoRoute) {
      const itemHandle = (item.handle ?? "").trim();
      let queryHandle = "";
      try {
        const parsed = new URL(href, "http://x");
        queryHandle = (
          parsed.searchParams.get("handle") ??
          parsed.searchParams.get("h") ??
          parsed.searchParams.get("record") ??
          ""
        ).trim();
      } catch {
        // ignore malformed URL
      }
      const resolvedHandle =
        itemHandle && !itemHandle.startsWith("https://")
          ? itemHandle
          : queryHandle && !queryHandle.startsWith("https://")
            ? queryHandle
            : "";
      if (!resolvedHandle) return null;
      return { handle: resolvedHandle, page: href };
    }
    return null;
  };
  return internalRouteHref ? tryHref(internalRouteHref) : tryHref(exactHref);
}

export function deduplicateEvidence(items: EvidenceItem[]): EvidenceItem[] {
  const byKey = new Map<string, EvidenceItem>();
  const order: string[] = [];
  for (const item of items) {
    const normHandle = (item.handle ?? "").trim().toLowerCase();
    const normExt = (item.external_url ?? "").trim().toLowerCase();
    const key = normHandle || `${item.system.toLowerCase()}::${normExt || (item.title ?? "").trim().toLowerCase()}`;
    const existing = byKey.get(key);
    if (!existing) {
      byKey.set(key, item);
      order.push(key);
    } else {
      byKey.set(key, {
        ...existing,
        opened: existing.opened || item.opened,
        can_open: item.can_open === false ? false : existing.can_open,
        external_url: existing.external_url || item.external_url,
        external_label: existing.external_label || item.external_label,
        open_url: existing.open_url || item.open_url,
        excerpt: existing.excerpt || item.excerpt,
        who: existing.who || item.who,
        when: existing.when || item.when,
        no_link: existing.no_link || item.no_link,
        why: existing.why || item.why,
        thread: existing.thread || item.thread,
        backs: (existing.backs ?? []).length > 0 ? existing.backs : item.backs,
        read_in: [...new Set([...(existing.read_in ?? []), ...(item.read_in ?? [])])],
        title: isGenericRecordTitle(existing.title) && !isGenericRecordTitle(item.title) ? item.title : existing.title,
      });
    }
  }
  return order.map((k) => byKey.get(k)!);
}

/** Shared system-breakdown counts for deduplicated evidence items (sorted largest first). */
export function summarizeEvidenceGroups(items: EvidenceItem[]): { label: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const item of items) {
    const label = groupLabelFor(item);
    counts.set(label, (counts.get(label) ?? 0) + 1);
  }
  return Array.from(counts.entries())
    .map(([label, count]) => ({ label, count }))
    .sort((a, b) => b.count - a.count);
}

function toDrawerSource(item: EvidenceItem): Source {
  const fields: Record<string, string> = {};
  if (item.who) fields.from = item.who;
  if (item.external_url) fields.original_url = item.external_url;
  const title = cleanEvidenceTitle(item);
  return {
    system: item.system,
    handle: item.handle,
    label: title || item.kind,
    quote: item.excerpt ?? null,
    fields: Object.keys(fields).length > 0 ? fields : null,
    open_url: item.external_url ?? item.open_url ?? null,
    as_of: item.when ?? null,
  };
}

const INITIAL_LIMIT = 8;

/**
 * Clean, scannable chain-of-custody list of exact original items Ask read
 * (emails, Teams messages, SharePoint files, calendar events, ERP records, web pages),
 * with 1-click direct links into SharePoint / Outlook / Teams / Business Central
 * and an in-app original inspector drawer that never dead-ends.
 */
export function EvidenceList({
  items,
  className,
}: {
  items: EvidenceItem[];
  className?: string;
}) {
  const { openRecord } = useW();
  const [groupFilter, setGroupFilter] = useState<string>("all");
  const [expanded, setExpanded] = useState(false);
  const [inspecting, setInspecting] = useState<EvidenceItem | null>(null);

  const dedupedItems = useMemo(() => deduplicateEvidence(items), [items]);

  const groups = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of dedupedItems) {
      const label = groupLabelFor(item);
      counts.set(label, (counts.get(label) ?? 0) + 1);
    }
    return Array.from(counts.entries());
  }, [dedupedItems]);

  // a reason every item gives ("Named in the answer") says nothing about any one of them
  const repeatedWhy = useMemo(() => {
    const n = new Map<string, number>();
    for (const item of dedupedItems) {
      const w = whyOf(item).toLowerCase();
      if (w) n.set(w, (n.get(w) ?? 0) + 1);
    }
    return new Set([...n.entries()].filter(([, c]) => c > 1).map(([w]) => w));
  }, [dedupedItems]);

  const filtered = useMemo(() => {
    if (groupFilter === "all") return dedupedItems;
    return dedupedItems.filter((item) => groupLabelFor(item) === groupFilter);
  }, [dedupedItems, groupFilter]);

  if (dedupedItems.length === 0) return null;

  const visible = expanded ? filtered : filtered.slice(0, INITIAL_LIMIT);
  const hiddenCount = filtered.length - visible.length;

  return (
    <div className={cn("min-w-0 space-y-2.5", className)} data-testid="evidence-list">
      {groups.length > 1 && (
        <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Filter sources by system">
          <button
            type="button"
            onClick={() => {
              setGroupFilter("all");
              setExpanded(false);
            }}
            className={cn(
              "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11.5px] transition-colors cursor-pointer",
              groupFilter === "all"
                ? "border-border-strong bg-bg font-medium text-fg shadow-2xs"
                : "border-transparent bg-surface/70 text-muted hover:text-fg",
            )}
          >
            <span>All</span>
            <span className="num text-[10.5px] text-faint">{dedupedItems.length}</span>
          </button>
          {groups.map(([label, count]) => (
            <button
              key={label}
              type="button"
              onClick={() => {
                setGroupFilter(label);
                setExpanded(false);
              }}
              className={cn(
                "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11.5px] transition-colors cursor-pointer",
                groupFilter === label
                  ? "border-border-strong bg-bg font-medium text-fg shadow-2xs"
                  : "border-transparent bg-surface/70 text-muted hover:text-fg",
              )}
            >
              <span>{label}</span>
              <span className="num text-[10.5px] text-faint">{count}</span>
            </button>
          ))}
        </div>
      )}

      <ul className="divide-y divide-border/70 overflow-hidden rounded-xl border border-border/80 bg-bg">
        {visible.map((item, idx) => {
          const identity = extractRecordIdentity({
            handle: item.handle,
            system: item.system,
            label: item.kind,
            title: item.title,
            who: item.who,
          });
          const displayTitle = cleanEvidenceTitle(item);
          const canOpen = item.can_open !== false;
          const extHref = canOpen
            ? safeHref(item.external_url) ?? (item.handle.startsWith("https://") ? safeHref(item.handle) : null)
            : null;
          const openHref = canOpen ? safeHref(item.open_url) : null;
          const internalRouteHref =
            openHref && !openHref.startsWith("/source") && openHref.startsWith("/")
              ? openHref
              : null;
          const canDrawerInspect =
            canOpen && !item.handle.startsWith("https://") &&
            (!internalRouteHref || Boolean(openHref?.startsWith("/source")));
          const exactHref = canOpen && !item.handle.startsWith("https://") ? exactRecordHref(item.handle, identity) : null;
          const recordSheetTarget = resolveInternalRecordTarget(item, internalRouteHref, exactHref);
          const showExactRecordLink =
            !extHref &&
            !internalRouteHref &&
            !recordSheetTarget &&
            Boolean(exactHref && !exactHref.startsWith("/source?"));
          const badgeLabel = groupLabelFor(item);
          const whoText = item.who ? cleanSenderName(item.who) || item.who : "";
          const whenText = formatWhen(item.when);
          // the kind the badge already says ("Calculation" beside "In-app calculation") is not said twice
          const kindText =
            item.kind &&
            !isGenericRecordTitle(item.kind) &&
            !badgeLabel.trim().toLowerCase().includes(item.kind.trim().toLowerCase())
              ? item.kind
              : "";
          const metaParts = [whoText, whenText, kindText].filter(Boolean);
          const trimmedExcerpt = readableExcerpt(cleanEvidenceExcerpt(item.excerpt));
          const showExcerpt =
            Boolean(trimmedExcerpt) &&
            trimmedExcerpt.toLowerCase() !== displayTitle.trim().toLowerCase() &&
            !/^source\s+of\s*:/i.test(trimmedExcerpt);
          const trimmedWhy = whyOf(item);
          const showWhy =
            Boolean(trimmedWhy) &&
            !repeatedWhy.has(trimmedWhy.toLowerCase()) &&
            !/^source\s+of\s*:/i.test(trimmedWhy) &&
            !/^(?:opened|read)\s+while\s+answering\.?$/i.test(trimmedWhy);
          const isSqlCalculation = item.handle.startsWith("sql://") && !isSavedQueryRow(item);
          const isFileMakerDesktop = !extHref && identity.onPremSystem === "FileMaker";
          const isCapturedCopy =
            !extHref &&
            !isSqlCalculation &&
            !isFileMakerDesktop &&
            canOpen && (item.opens_copy === true || isCapturedCopyNote(item.no_link));
          const showCustomNoLink =
            !extHref &&
            Boolean(item.no_link) &&
            !isCapturedCopy &&
            !isSqlCalculation &&
            !isFileMakerDesktop;

          return (
            <li
              key={`${item.handle}-${idx}`}
              data-testid="evidence-item"
              className="group/ev flex flex-col gap-2 px-3 py-2 transition-colors hover:bg-hover/35 sm:flex-row sm:items-center sm:justify-between sm:gap-3"
            >
              <div className="flex min-w-0 flex-1 items-start gap-2.5">
                <SystemCode system={item.system} size={18} bare className="mt-0.5 shrink-0" />
                <div className="min-w-0 flex-1 space-y-0.5">
                  <div className="flex flex-wrap items-center gap-1.5">
                    {extHref ? (
                      <a
                        href={extHref}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="min-w-0 break-words text-[13px] font-medium leading-snug text-fg hover:text-accent hover:underline"
                      >
                        {displayTitle}
                      </a>
                    ) : recordSheetTarget ? (
                      <button
                        type="button"
                        onClick={() => openRecord(recordSheetTarget.handle, recordSheetTarget.page)}
                        data-testid="evidence-title-sheet"
                        className="min-w-0 text-left break-words text-[13px] font-medium leading-snug text-fg hover:text-accent hover:underline cursor-pointer"
                      >
                        {displayTitle}
                      </button>
                    ) : canDrawerInspect ? (
                      <button
                        type="button"
                        onClick={() => setInspecting(item)}
                        className="min-w-0 text-left break-words text-[13px] font-medium leading-snug text-fg hover:text-accent hover:underline cursor-pointer"
                      >
                        {displayTitle}
                      </button>
                    ) : internalRouteHref ? (
                      <Link
                        href={internalRouteHref}
                        className="min-w-0 break-words text-[13px] font-medium leading-snug text-fg hover:text-accent hover:underline"
                      >
                        {displayTitle}
                      </Link>
                    ) : exactHref ? (
                      <Link
                        href={exactHref}
                        className="min-w-0 break-words text-[13px] font-medium leading-snug text-fg hover:text-accent hover:underline"
                      >
                        {displayTitle}
                      </Link>
                    ) : (
                      <span className="min-w-0 break-words text-[13px] font-medium leading-snug text-fg">
                        {displayTitle}
                      </span>
                    )}
                    {!isFileMakerDesktop && (
                      <span
                        data-testid="evidence-source-badge"
                        className="inline-flex shrink-0 items-center rounded-sm border border-border/80 bg-surface/70 px-1.5 py-px text-[10px] font-medium text-muted"
                      >
                        {badgeLabel}
                      </span>
                    )}
                    {!extHref && !isSqlCalculation && identity.onPremSystem && (
                      <span
                        data-testid="evidence-onprem-badge"
                        className="inline-flex shrink-0 items-center rounded-sm border border-border/70 bg-surface px-1.5 py-px text-[10px] font-medium text-muted"
                      >
                        {identity.onPremSystem === "FileMaker" ? "FileMaker (desktop)" : "On-prem"}
                      </span>
                    )}
                  </div>
                  {metaParts.length > 0 && (
                    <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11.5px] text-muted">
                      {metaParts.map((part, pi) => (
                        <span key={pi} className="inline-flex items-center gap-1.5">
                          {pi > 0 && <span className="text-faint" aria-hidden>·</span>}
                          <span className="max-w-[260px] truncate">{part}</span>
                        </span>
                      ))}
                    </div>
                  )}
                  {showExcerpt && (
                    <p className="line-clamp-2 pt-0.5 text-[11.5px] leading-[16px] text-muted" data-testid="evidence-quote">
                      “{trimmedExcerpt}”
                    </p>
                  )}
                  {showWhy && (
                    <p className="line-clamp-1 pt-0.5 text-[11.5px] text-faint" data-testid="evidence-why">{trimmedWhy}</p>
                  )}
                  {showCustomNoLink && (
                    <p className="pt-0.5 text-[11.5px] text-faint" data-testid="evidence-no-link">{item.no_link}</p>
                  )}
                </div>
              </div>

              {/* one action per row, always "Open" at the right edge (whatever opens it: the system, the
                  captured copy, the record beside, the calculation); "Inspect" and the full page show
                  on hover, to its left, where they add a view */}
              <div className="flex shrink-0 items-center gap-1 pl-6 sm:pl-0">
                {(() => {
                  const quiet = "inline-flex h-7 items-center whitespace-nowrap rounded-md px-2 text-[11.5px] font-medium text-muted opacity-0 transition-opacity hover:text-fg focus-visible:opacity-100 group-hover/ev:opacity-100 cursor-pointer";
                  // the primary already opens the drawer or the record: no second way to the same view
                  if (extHref && recordSheetTarget) return <button type="button" onClick={() => openRecord(recordSheetTarget.handle, recordSheetTarget.page)} data-testid="evidence-inspect" className={quiet}>Inspect</button>;
                  if (extHref && internalRouteHref && !canDrawerInspect) return <Link href={internalRouteHref} data-testid="evidence-inspect-link" className={quiet}>Inspect</Link>;
                  if (canDrawerInspect && !isSqlCalculation && (extHref || recordSheetTarget || (item.handle.startsWith("graph-mail://") && openHref?.startsWith("/source")) || (showExactRecordLink && exactHref))) return <button type="button" onClick={() => setInspecting(item)} data-testid="evidence-inspect" className={quiet}>Inspect</button>;
                  return null;
                })()}
                {recordSheetTarget && (
                  <Link
                    href={recordSheetTarget.page}
                    data-testid="evidence-open-page"
                    title="Open full page"
                    aria-label={`Open full page for ${displayTitle}`}
                    className="inline-flex h-7 items-center whitespace-nowrap rounded-md px-2 text-[11.5px] font-medium text-muted opacity-0 transition-opacity hover:text-fg focus-visible:opacity-100 group-hover/ev:opacity-100"
                  >
                    Full page
                  </Link>
                )}
                {(() => {
                  const cls = "inline-flex h-7 items-center gap-1 whitespace-nowrap rounded-md border border-border bg-bg px-2.5 text-[11.5px] font-medium text-fg transition-colors hover:border-accent/50 hover:text-accent cursor-pointer";
                  const label = (<><span>Open</span><ArrowUpRight className="size-3 shrink-0" strokeWidth={2} aria-hidden /></>);
                  if (extHref) return <a href={extHref} target="_blank" rel="noopener noreferrer" data-testid="evidence-open-external" title={defaultExternalLabel(item)} aria-label={defaultExternalLabel(item)} className={cls}>{label}</a>;
                  if (recordSheetTarget) return <button type="button" onClick={() => openRecord(recordSheetTarget.handle, recordSheetTarget.page)} data-testid="evidence-open-record-sheet" title="Open the record beside the answer" aria-label="Open the record" className={cls}>{label}</button>;
                  if (item.handle.startsWith("graph-mail://") && openHref?.startsWith("/source")) return <Link href={openHref} data-testid="evidence-open-copy" title={isCapturedCopy ? (item.no_link ?? undefined) : "Open the message"} aria-label={isCapturedCopy ? "Open the captured copy" : "Open the message"} className={cls}>{label}</Link>;
                  if (isSqlCalculation && canDrawerInspect) return <button type="button" onClick={() => setInspecting(item)} data-testid="evidence-open-calculation" title="How this figure was worked out" aria-label="Open the calculation" className={cls}>{label}</button>;
                  if (showExactRecordLink && exactHref) return <Link href={exactHref} data-testid="evidence-open-record" className={cls}>{label}</Link>;
                  if (canDrawerInspect) return <button type="button" onClick={() => setInspecting(item)} data-testid="evidence-open-source" className={cls}>{label}</button>;
                  if (internalRouteHref) return <Link href={internalRouteHref} data-testid="evidence-inspect-link" className={cls}>{label}</Link>;
                  return null;
                })()}
              </div>
            </li>
          );
        })}
      </ul>

      {hiddenCount > 0 && (
        <button
          type="button"
          onClick={() => setExpanded(true)}
          className="inline-flex h-7 items-center rounded-md border border-border bg-bg px-2.5 text-[11.5px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
        >
          Show all {filtered.length} sources (+{hiddenCount} more)
        </button>
      )}

      {inspecting && (
        <EvidenceDrawer
          source={toDrawerSource(inspecting)}
          open={true}
          onOpenChange={(open) => {
            if (!open) setInspecting(null);
          }}
        />
      )}
    </div>
  );
}
