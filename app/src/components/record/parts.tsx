"use client";

// The record page's vocabulary, shared by every record type: the same section titles, figures,
// properties, order line and list rows as Today's detail pane, drawn at page size.

import { ArrowUpRight } from "@/lib/icons";
import Link from "next/link";
import { useState } from "react";
import { cn } from "@/lib/cn";
import { businessToday, formatDate } from "@/lib/format";
import type { Shown, Status } from "@/lib/status";
import type { Source } from "@/lib/types";
import { EvidenceDrawer } from "../source-chip";
import { daysIn, DoneRing, lateFigure, OpenRing, StatusGlyph } from "../ui/glyphs";
import { STATUS_INK } from "../ui/status-badge";
import { LIMIT_MS, StillReading, useSlow } from "../ui/skeleton";

export function SectionTitle({ children, aside, as: Tag = "h2", className }: { children: React.ReactNode; aside?: React.ReactNode; as?: "h2" | "h3"; className?: string }) {
  return (
    <div className={cn("mb-3 flex min-h-4 items-baseline justify-between gap-3", className)}>
      <Tag className="text-[12px] font-medium leading-4 text-muted">{children}</Tag>
      {aside}
    </div>
  );
}

/** A quiet text button for a section's corner: "All 12", "Fewer". */
export function MoreButton({ children, onClick, testId, expanded }: { children: React.ReactNode; onClick: () => void; testId?: string; expanded?: boolean }) {
  return (
    <button type="button" onClick={onClick} aria-expanded={expanded} className="text-[12px] font-medium text-muted hover:text-fg cursor-pointer" data-testid={testId}>
      {children}
    </button>
  );
}

/** A status as its shape: late with days sweeps the ring; the words beside it stay in ink. */
export function Glyph({ status, days, size = 14 }: { status: Status; days?: number | null; size?: number }) {
  if (status === "late") return null;
  if (status === "risk") return <OpenRing size={size} />;
  if (status === "ok") return <DoneRing size={size} />;
  if (status === "neutral") return <OpenRing size={size} tone="neutral" />;
  return <StatusGlyph status={status} size={size} />;
}

export { daysIn };

/** A status line's item: glyph, then the words in ink. */
export function Fact({ shown, className }: { shown: Shown; className?: string }) {
  return (
    <span className={cn("inline-flex items-center gap-1.5 font-medium", shown.status === "neutral" ? "text-muted font-normal" : shown.status === "late" && daysIn(shown.label) != null ? lateFigure(daysIn(shown.label)) : STATUS_INK[shown.status], className)} data-status={shown.status}>
      <Glyph status={shown.status} />
      {shown.label}
    </span>
  );
}

/** One figure: a small label, the figure large, its unit beside it; words in a figure's place are said quietly. */
export function Figure({
  label,
  value,
  unit,
  status,
  days,
  source,
  children,
  testId,
}: {
  label: string;
  value: string;
  unit?: string | null;
  status?: Status;
  days?: number | null;
  source?: Source;
  children?: React.ReactNode;
  testId?: string;
}) {
  const [open, setOpen] = useState(false);
  const words = !/\d/.test(value);
  const flagged = status && status !== "neutral";
  const body = (
    <>
      <span className="flex items-center gap-1.5 text-[12px] leading-4 text-muted">
        {flagged && <Glyph status={status} days={days} size={12} />}
        {label}
      </span>
      <span className="mt-1 flex items-baseline gap-1.5 whitespace-nowrap">
        <span className={cn(words ? "text-[13px] leading-7 text-muted" : "text-[24px] leading-7 font-semibold tracking-[-0.02em] tabular-nums", status === "late" && days != null && days > 0 && lateFigure(days), source && "group-hover:underline decoration-1 underline-offset-4")}>{value}</span>
        {unit && <span className="truncate text-[13px] font-medium text-muted">{unit}</span>}
      </span>
    </>
  );
  return (
    <div className="min-w-0" data-testid={testId}>
      {source ? (
        <>
          <button type="button" onClick={() => setOpen(true)} className="group block max-w-full text-left cursor-pointer" title="Open the source">
            {body}
          </button>
          {open && <EvidenceDrawer source={source} open={open} onOpenChange={setOpen} />}
        </>
      ) : (
        <div>{body}</div>
      )}
      {children}
    </div>
  );
}

/** A thin progress bar with its percentage, under a figure. */
export function Progress({ pct }: { pct: number }) {
  return (
    <div className="mt-2 flex items-center gap-2">
      <span className="relative h-1 w-24 overflow-hidden rounded-[999px] bg-[color-mix(in_srgb,var(--fg)_10%,transparent)]">
        <span className="absolute inset-y-0 left-0 rounded-[999px] bg-fg/70" style={{ width: `${Math.max(3, Math.min(100, pct))}%` }} />
      </span>
      <span className="text-[12px] num text-muted">{pct}%</span>
    </div>
  );
}

const LONG_DETAIL_LABEL = /^(?:body(?: preview| text)?|description|notes?|summary|content|agenda|message)$/i;

/** True when a Details row contains prose or long text better displayed stacked full-width. */
export function isLongDetailValue(label: string, value: string | null | undefined): boolean {
  if (!value) return false;
  const t = value.trim();
  return LONG_DETAIL_LABEL.test(label.trim()) || t.length > 100 || t.includes("\n");
}

/** A label and its value in the inspector, top-aligned with clean wrapping and optional stacked prose mode. */
export function Property({ label, children, stacked = false }: { label: string; children: React.ReactNode; stacked?: boolean }) {
  if (stacked) {
    return (
      <div className="py-2 first:pt-0">
        <dt className="text-[14px] leading-5 font-medium text-muted">{label}</dt>
        <dd className="mt-1 min-w-0 text-[16px] leading-relaxed whitespace-pre-line break-words [overflow-wrap:anywhere] text-fg">{children}</dd>
      </div>
    );
  }
  return (
    <div className="grid grid-cols-[minmax(96px,128px)_minmax(0,1fr)] items-start gap-x-3 gap-y-1 py-1.5">
      <dt className="text-[14px] leading-6 text-muted">{label}</dt>
      <dd className="min-w-0 text-[16px] leading-6 text-fg break-words [overflow-wrap:anywhere]">{children}</dd>
    </div>
  );
}

/** A link row in the inspector: the name, an arrow on hover. */
export function LinkRow({ href, children, aside }: { href: string; children: React.ReactNode; aside?: React.ReactNode }) {
  return (
    <Link href={href} className="group flex min-h-8 w-full max-w-full items-center justify-between gap-2 overflow-hidden rounded-lg px-2 py-1 text-[13px] leading-[18px] hover:bg-hover">
      <span className="min-w-0 truncate">{children}</span>
      <span className="flex shrink-0 items-center gap-2">
        {aside}
        <ArrowUpRight className="size-3.5 text-faint group-hover:text-fg" aria-hidden />
      </span>
    </Link>
  );
}

export const DAY = 86_400_000;

/** A day as a time: an ISO date, or BC's "Mar 28, 2026". */
export function dayOf(v: string | null | undefined): number | null {
  if (!v) return null;
  const d = /^\d{4}-\d{2}-\d{2}/.test(v) ? new Date(`${v.slice(0, 10)}T12:00:00Z`) : new Date(`${v} 12:00 UTC`);
  return Number.isNaN(d.getTime()) ? null : d.getTime();
}

const short = (t: number) => formatDate(new Date(t).toISOString().slice(0, 10), { short: true });

const STALE_OPEN_STATES = new Set(["stale", "nothing_outstanding", "copy_of_record", "probably_closed"]);

/**
 * The order's life on one line: ordered, needed, today. The days past the needed-by date are
 * hatched; with no needed-by date the line after the order is left open. `saidAbove`: the page
 * header already says how late, so the label is read aloud only, never drawn a second time.
 * Stale/historical orders or impossible dates (needed < ordered) render calm amber/muted neutral
 * status instead of a bright red candy-cane emergency bar.
 */
export function OrderLine({
  ordered,
  needed,
  neededLabel = "Needed by",
  daysLate,
  end: endLabel = "Today",
  saidAbove = false,
  closed = false,
  stale = false,
  openState = null,
  receivedPct = null,
}: {
  ordered: number | null;
  needed: number | null;
  neededLabel?: string;
  daysLate?: number | null;
  end?: string;
  saidAbove?: boolean;
  closed?: boolean;
  stale?: boolean;
  openState?: string | null;
  receivedPct?: number | null;
}) {
  const now = Date.now();
  if (ordered == null && needed == null) return null;
  const dateAnomaly = ordered != null && needed != null && needed < ordered;
  const start = Math.min(...[ordered, needed].filter((x): x is number => x != null));
  const end = Math.max(now, ordered ?? now, needed ?? now);
  const span = Math.max(1, end - start);
  const clampPct = (v: number) => Math.max(0, Math.min(100, v));
  const at = (t: number) => clampPct(((t - start) / span) * 100);
  const late = !closed && needed != null && now > needed;
  const lateDays = late ? (daysLate ?? Math.round((now - needed!) / DAY)) : 0;
  const normOpenState = (openState ?? "").trim().toLowerCase().replace(/\s+/g, "_");
  const isHistoricalStale =
    dateAnomaly ||
    stale ||
    STALE_OPEN_STATES.has(normOpenState) ||
    (late && lateDays > 120 && receivedPct != null && receivedPct >= 80);
  const orderedAt = ordered != null ? at(ordered) : null;
  const neededAt = needed != null ? at(needed) : null;
  const calmStatusText = dateAnomaly
    ? "Dates out of order · needs review"
    : receivedPct != null && receivedPct >= 80
      ? `Stale · ${Math.round(receivedPct)}% received · needs closing`
      : `Historical · ${lateDays}d since due`;

  return (
    <div className="pt-1" data-testid="order-line" data-stale={isHistoricalStale ? "true" : undefined}>
      <div className="relative h-[18px]">
        {late && neededAt != null && !isHistoricalStale && (
          <span className={cn("absolute top-0 -translate-x-1/2 text-[12px] leading-4 font-medium whitespace-nowrap", lateFigure(lateDays), saidAbove && "sr-only")} style={{ left: `${Math.min(88, Math.max(neededAt + (100 - neededAt) / 2, 12))}%` }}>
            {lateDays} days late
          </span>
        )}
        {(late || dateAnomaly) && isHistoricalStale && (
          <span
            data-testid="order-line-stale-status"
            className="absolute top-0 -translate-x-1/2 text-[12px] leading-4 font-medium whitespace-nowrap text-muted"
            style={{ left: `${Math.min(84, Math.max((neededAt ?? 30) + (100 - (neededAt ?? 30)) / 2, 20))}%` }}
          >
            {calmStatusText}
          </span>
        )}
      </div>
      <div className="relative mt-1 h-[6px] rounded-[999px] bg-[color-mix(in_srgb,var(--fg)_10%,transparent)]">
        {neededAt != null ? (
          <>
            <span className="absolute inset-y-0 left-0 rounded-l-[999px] bg-[color-mix(in_srgb,var(--fg)_22%,transparent)]" style={{ width: `${neededAt}%` }} />
            {late && (
              isHistoricalStale ? (
                <span
                  data-testid="order-line-calm-bar"
                  className="absolute inset-y-0 right-0 rounded-r-[999px]"
                  style={{ left: `${neededAt}%`, background: "color-mix(in srgb, var(--dot-risk) 32%, transparent)" }}
                />
              ) : (
                <span
                  data-testid="order-line-late-bar"
                  className="absolute inset-y-0 right-0 rounded-r-[999px]"
                  style={{ left: `${neededAt}%`, background: "repeating-linear-gradient(135deg, var(--dot-late) 0 2px, color-mix(in srgb, var(--dot-late) 28%, transparent) 2px 5px)" }}
                />
              )
            )}
          </>
        ) : (
          <span className="absolute inset-0 rounded-[999px]" style={{ background: "repeating-linear-gradient(90deg, color-mix(in srgb, var(--fg) 22%, transparent) 0 4px, transparent 4px 8px)" }} />
        )}
        {[orderedAt, neededAt, 100].map((p, i) =>
          p == null ? null : (
            <span
              key={i}
              className={cn(
                "absolute top-1/2 size-[10px] -translate-x-1/2 -translate-y-1/2 rounded-[999px] border-2 border-bg",
                i === 2
                  ? late
                    ? isHistoricalStale
                      ? "bg-dot-risk"
                      : "bg-late"
                    : "bg-fg"
                  : "bg-[color-mix(in_srgb,var(--fg)_55%,var(--bg))]",
              )}
              style={{ left: `${p}%` }}
            />
          ),
        )}
      </div>
      <div className="relative mt-2 h-8 text-[12px] leading-4">
        {ordered != null && (
          <span
            className={cn("absolute top-0", dateAnomaly ? "-translate-x-1/2 text-center" : "left-0")}
            style={dateAnomaly && orderedAt != null ? { left: `${Math.min(70, Math.max(orderedAt, 32))}%` } : undefined}
          >
            <span className="block whitespace-nowrap text-muted">Ordered</span>
            <span className="block whitespace-nowrap font-medium">{short(ordered)}</span>
          </span>
        )}
        {needed != null && neededAt != null && (
          <span
            className={cn("absolute top-0", dateAnomaly ? "left-0" : "-translate-x-1/2 text-center")}
            style={dateAnomaly ? undefined : { left: `${Math.min(70, Math.max(neededAt, 30))}%` }}
          >
            <span className="block whitespace-nowrap text-muted">{neededLabel}</span>
            <span className="block whitespace-nowrap font-medium">{short(needed)}</span>
          </span>
        )}
        {needed == null && (
          <span className="absolute top-0 left-1/2 -translate-x-1/2 text-center">
            <span className="block text-muted">Needed by</span>
            <span className="block font-medium">Not on record</span>
          </span>
        )}
        <span className="absolute right-0 top-0 text-right">
          <span className="block text-muted">{endLabel}</span>
          <span className="block font-medium">{formatDate(businessToday(new Date(now)), { short: true })}</span>
        </span>
      </div>
    </div>
  );
}

/** Lines of placeholder while a part of the page is read. */
export function Bars({ n = 3, className, label = "This part of the page" }: { n?: number; className?: string; label?: string }) {
  const over = useSlow(LIMIT_MS);
  return (
    <>
    {over && <StillReading label={label} className={className} since={Date.now() - LIMIT_MS} />}
    <div className={cn("space-y-3 pt-1", className)} aria-hidden>
      {Array.from({ length: n }, (_, i) => (
        <div key={i} className={cn("skeleton h-3.5", ["w-[72%]", "w-[58%]", "w-[66%]", "w-[44%]", "w-[52%]"][i % 5])} />
      ))}
    </div>
    </>
  );
}
