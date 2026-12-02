"use client";

import { ArrowUpRight, ExternalLink, FileText } from "@/lib/icons";
import Link from "next/link";
import { useMemo, useState } from "react";
import { cn } from "@/lib/cn";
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

function groupLabelFor(item: EvidenceItem): string {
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

function defaultExternalLabel(item: EvidenceItem): string {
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

function cleanEvidenceTitle(item: EvidenceItem): string {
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

function deduplicateEvidence(items: EvidenceItem[]): EvidenceItem[] {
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
        external_url: existing.external_url || item.external_url,
        external_label: existing.external_label || item.external_label,
        open_url: existing.open_url || item.open_url,
        excerpt: existing.excerpt || item.excerpt,
        who: existing.who || item.who,
        when: existing.when || item.when,
        title: isGenericRecordTitle(existing.title) && !isGenericRecordTitle(item.title) ? item.title : existing.title,
      });
    }
  }
  return order.map((k) => byKey.get(k)!);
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

  const filtered = useMemo(() => {
    if (groupFilter === "all") return dedupedItems;
    return dedupedItems.filter((item) => groupLabelFor(item) === groupFilter);
  }, [dedupedItems, groupFilter]);

  if (dedupedItems.length === 0) return null;

  const visible = expanded ? filtered : filtered.slice(0, INITIAL_LIMIT);
  const hiddenCount = filtered.length - visible.length;

  return (
    <div className={cn("space-y-2", className)} data-testid="evidence-list">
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
                ? "border-border-strong bg-bg font-medium text-fg"
                : "border-transparent bg-surface/60 text-muted hover:text-fg",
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
                  ? "border-border-strong bg-bg font-medium text-fg"
                  : "border-transparent bg-surface/60 text-muted hover:text-fg",
              )}
            >
              <span>{label}</span>
              <span className="num text-[10.5px] text-faint">{count}</span>
            </button>
          ))}
        </div>
      )}

      <ul className="divide-y divide-border/70 rounded-xl border border-border/80 bg-surface/35">
        {visible.map((item, idx) => {
          const identity = extractRecordIdentity({
            handle: item.handle,
            system: item.system,
            label: item.kind,
            title: item.title,
            who: item.who,
          });
          const displayTitle = cleanEvidenceTitle(item);
          const extHref =
            safeHref(item.external_url) ?? (item.handle.startsWith("https://") ? safeHref(item.handle) : null);
          const openHref = safeHref(item.open_url);
          const internalRouteHref =
            openHref && !openHref.startsWith("/source") && openHref.startsWith("/")
              ? openHref
              : null;
          const canDrawerInspect =
            !item.handle.startsWith("https://") &&
            (!internalRouteHref || Boolean(openHref?.startsWith("/source")));
          const exactHref = !item.handle.startsWith("https://") ? exactRecordHref(item.handle, identity) : null;
          const showExactRecordLink =
            !extHref &&
            !internalRouteHref &&
            Boolean(exactHref && !exactHref.startsWith("/source?"));
          const badgeLabel = groupLabelFor(item);
          const whoText = item.who ? cleanSenderName(item.who) || item.who : "";
          const whenText = formatWhen(item.when);
          const kindText =
            item.kind &&
            !isGenericRecordTitle(item.kind) &&
            item.kind.trim().toLowerCase() !== badgeLabel.trim().toLowerCase()
              ? item.kind
              : "";
          const metaParts = [kindText, whoText, whenText].filter(Boolean);
          const showExcerpt =
            item.excerpt &&
            item.excerpt.trim().toLowerCase() !== displayTitle.trim().toLowerCase();

          return (
            <li
              key={`${item.handle}-${idx}`}
              data-testid="evidence-item"
              className="flex flex-col gap-2 px-3 py-2.5 sm:flex-row sm:items-start sm:justify-between sm:gap-3"
            >
              <div className="flex min-w-0 flex-1 items-start gap-2.5">
                <SystemCode system={item.system} size={20} className="mt-0.5 shrink-0" />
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
                    <span
                      data-testid="evidence-source-badge"
                      className="inline-flex shrink-0 items-center rounded-sm border border-border bg-bg px-1.5 py-px text-[10px] font-medium text-muted"
                    >
                      {badgeLabel}
                    </span>
                    {!extHref && identity.onPremSystem && (
                      <span
                        data-testid="evidence-onprem-badge"
                        className="inline-flex shrink-0 items-center rounded-sm border border-border/70 bg-surface px-1.5 py-px text-[10px] font-medium text-muted"
                      >
                        On-prem
                      </span>
                    )}
                    {item.opened && (
                      <span className="inline-flex shrink-0 items-center rounded-sm bg-ok/12 px-1.5 py-px text-[10px] font-medium text-ok">
                        Read
                      </span>
                    )}
                  </div>
                  {metaParts.length > 0 && (
                    <div className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[11.5px] text-muted">
                      {metaParts.map((part, pi) => (
                        <span key={pi} className="inline-flex items-center gap-1.5">
                          {pi > 0 && <span className="text-faint" aria-hidden>·</span>}
                          <span className="truncate max-w-[260px]">{part}</span>
                        </span>
                      ))}
                    </div>
                  )}
                  {showExcerpt && (
                    <p className="line-clamp-3 pt-0.5 text-[12px] leading-[17px] text-muted" data-testid="evidence-quote">
                      “{item.excerpt}”
                    </p>
                  )}
                  {item.why && (
                    <p className="pt-0.5 text-[11.5px] text-faint" data-testid="evidence-why">{item.why}</p>
                  )}
                  {!extHref && item.no_link && (
                    <p className="pt-0.5 text-[11.5px] text-faint" data-testid="evidence-no-link">{item.no_link}</p>
                  )}
                </div>
              </div>

              <div className="flex shrink-0 flex-wrap items-center gap-1.5 pl-7 sm:pl-0">
                {extHref && (
                  <a
                    href={extHref}
                    target="_blank"
                    rel="noopener noreferrer"
                    data-testid="evidence-open-external"
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-border-strong/70 bg-bg px-2.5 text-[11.5px] font-medium text-fg transition-colors hover:border-accent/50 hover:text-accent"
                  >
                    <span>{defaultExternalLabel(item)}</span>
                    <ExternalLink className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                  </a>
                )}
                {!extHref && item.handle.startsWith("graph-mail://") && openHref?.startsWith("/source") && (
                  <Link
                    href={openHref}
                    data-testid="evidence-open-copy"
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-border-strong/70 bg-bg px-2.5 text-[11.5px] font-medium text-fg transition-colors hover:border-accent/50 hover:text-accent"
                  >
                    <span>Open the copy</span>
                    <ArrowUpRight className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                  </Link>
                )}
                {showExactRecordLink && exactHref && (
                  <Link
                    href={exactHref}
                    data-testid="evidence-open-record"
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-border-strong/70 bg-bg px-2.5 text-[11.5px] font-medium text-fg transition-colors hover:border-accent/50 hover:text-accent"
                  >
                    <span>Open record</span>
                    <ArrowUpRight className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                  </Link>
                )}
                {canDrawerInspect && (
                  <button
                    type="button"
                    onClick={() => setInspecting(item)}
                    data-testid="evidence-inspect"
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg/70 px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
                  >
                    <FileText className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    <span>Inspect</span>
                  </button>
                )}
                {!canDrawerInspect && internalRouteHref && (
                  <Link
                    href={internalRouteHref}
                    data-testid="evidence-inspect-link"
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg/70 px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg"
                  >
                    <FileText className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    <span>Open record</span>
                  </Link>
                )}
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
