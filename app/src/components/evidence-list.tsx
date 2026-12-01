"use client";

import { ExternalLink, FileText } from "@/lib/icons";
import { useMemo, useState } from "react";
import { cn } from "@/lib/cn";
import { formatDate, safeHref } from "@/lib/format";
import type { EvidenceItem, Source } from "@/lib/types";
import { EvidenceDrawer } from "./source-chip";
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
  Sage: "Sage",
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

function toDrawerSource(item: EvidenceItem): Source {
  const fields: Record<string, string> = {};
  if (item.who) fields.from = item.who;
  if (item.external_url) fields.original_url = item.external_url;
  return {
    system: item.system,
    handle: item.handle,
    label: item.title || item.kind,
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
 * and an in-app original inspector drawer.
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

  const groups = useMemo(() => {
    const counts = new Map<string, number>();
    for (const item of items) {
      const label = groupLabelFor(item);
      counts.set(label, (counts.get(label) ?? 0) + 1);
    }
    return Array.from(counts.entries());
  }, [items]);

  const filtered = useMemo(() => {
    if (groupFilter === "all") return items;
    return items.filter((item) => groupLabelFor(item) === groupFilter);
  }, [items, groupFilter]);

  if (items.length === 0) return null;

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
            <span className="num text-[10.5px] text-faint">{items.length}</span>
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
          const extHref = safeHref(item.external_url);
          const canInspect = Boolean(item.open_url) && !item.handle.startsWith("https://");
          const whoText = item.who ? cleanSenderName(item.who) || item.who : "";
          const whenText = formatWhen(item.when);
          const metaParts = [item.kind, whoText, whenText].filter(Boolean);
          const showExcerpt =
            item.excerpt &&
            item.excerpt.trim().toLowerCase() !== item.title.trim().toLowerCase();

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
                        {item.title}
                      </a>
                    ) : canInspect ? (
                      <button
                        type="button"
                        onClick={() => setInspecting(item)}
                        className="min-w-0 text-left break-words text-[13px] font-medium leading-snug text-fg hover:text-accent hover:underline cursor-pointer"
                      >
                        {item.title}
                      </button>
                    ) : (
                      <span className="min-w-0 break-words text-[13px] font-medium leading-snug text-fg">
                        {item.title}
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
                    <p className="line-clamp-2 pt-0.5 text-[12px] leading-[17px] text-muted">
                      “{item.excerpt}”
                    </p>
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
                {canInspect && (
                  <button
                    type="button"
                    onClick={() => setInspecting(item)}
                    data-testid="evidence-inspect"
                    className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg/70 px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
                  >
                    <FileText className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    <span>View</span>
                  </button>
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
