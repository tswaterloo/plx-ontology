"use client";

// Glass-Box Verification card/accordion ("What It Checked & Why") for Assist detail views.
// Zero black box: surfaces (1) Sources Checked (N) with clickable Email/PDF/Workbook/BC/Portal
// links, (2) Why This Recommendation + alternatives considered/ruled out, and (3) an explicit
// amber Unverified / Data Gaps callout whenever anything was unread, stale, or assumed.
import {
  AlertTriangle,
  ArrowUpRight,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  ExternalLink,
  FileSearch,
  ShieldCheck,
} from "@/lib/icons";
import Link from "next/link";
import { useState, type ReactNode } from "react";

export type GlassBoxSource = {
  key: string;
  label: string;
  kindLabel: string;
  extHref?: string | null;
  extLabel?: string;
  appHref?: string | null;
  onInspect?: () => void;
};

export type GlassBoxAlternative = {
  label: string;
  status: "considered" | "ruled_out" | "held_back";
  detail?: string;
};

/** Infer a concise source-type tag (Email, PDF, Workbook, BC, Portal, Teams, SharePoint, MC, Record). */
export function classifyGlassBoxSourceKind(label: string, href?: string | null, system?: string | null): string {
  const hay = `${label} ${href ?? ""} ${system ?? ""}`.toLowerCase();
  if (/\.xlsx?\b|\.csv\b|workbook|spreadsheet|cost\s*sheet/i.test(hay)) return "Workbook";
  if (/\.pdf\b|invoice\s+pdf|coa\b|bol\b/i.test(hay)) return "PDF";
  if (/outlook|graph-mail|mail:\/\/|mailto:|email/i.test(hay)) return "Email";
  if (/teams\.microsoft|teams-chat|teams-channel|\bteams\b/i.test(hay)) return "Teams";
  if (/sharepoint|onedrive/i.test(hay)) return "SharePoint";
  if (/businesscentral|business\s+central|\bbc\b|bc:\/\//i.test(hay)) return "BC";
  if (/mc\.plxcustomer|mission\s+control|\btask-\d/i.test(hay)) return "Mission Control";
  if (/plxcustomer|\bportal\b/i.test(hay)) return "Portal";
  return system?.trim() || "Record";
}

export function GlassBoxTrace({
  sources,
  extraSourceCount = 0,
  rationale,
  alternatives = [],
  gaps = [],
  confidenceLabel,
  renderInline,
  onShowTrail,
  testId = "glass-box-verification",
  trailTestId,
  sourcesTestId,
  className = "",
  footerSlot,
  sourcesSlot,
}: {
  sources: GlassBoxSource[];
  extraSourceCount?: number;
  rationale: string[];
  alternatives?: GlassBoxAlternative[];
  gaps?: string[];
  confidenceLabel?: string | null;
  renderInline?: (text: string) => ReactNode;
  onShowTrail?: () => void;
  testId?: string;
  trailTestId?: string;
  sourcesTestId?: string;
  className?: string;
  footerSlot?: ReactNode;
  /** Replaces the source chips with a full evidence list (each source's line and original link). */
  sourcesSlot?: ReactNode;
}) {
  const [expanded, setExpanded] = useState(true);
  const totalSources = sources.length + Math.max(0, extraSourceCount);
  const hasContent =
    totalSources > 0 || rationale.length > 0 || alternatives.length > 0 || gaps.length > 0 || Boolean(footerSlot) || Boolean(sourcesSlot);

  if (!hasContent) return null;

  const renderText = (text: string) => (renderInline ? renderInline(text) : text);

  return (
    <section
      className={`rounded-[12px] border border-[var(--w-line)] bg-[var(--w-well)]/75 px-4 py-3 ${className}`}
      data-testid={testId}
      aria-label="What it checked and why"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setExpanded((v) => !v)}
          aria-expanded={expanded}
          data-testid="glassbox-toggle"
          className="inline-flex items-center gap-1.5 text-left text-[12.5px] font-semibold text-[var(--w-ink)] hover:text-[var(--w-accent)] cursor-pointer"
        >
          <ShieldCheck className="size-3.5 shrink-0 text-[var(--w-accent)]" aria-hidden />
          <span>What It Checked &amp; Why</span>
          <span className="ml-1 rounded-md border border-[var(--w-line)] bg-[var(--w-canvas)] px-1.5 py-0.5 text-[11px] font-medium text-[var(--w-ink-2)]">
            {totalSources} {totalSources === 1 ? "source" : "sources"}
          </span>
          {gaps.length > 0 && (
            <span
              className="rounded-md bg-[var(--w-amber-tint)] px-1.5 py-0.5 text-[11px] font-semibold text-[var(--w-amber)]"
              data-testid="glassbox-gaps-badge"
            >
              {gaps.length} {gaps.length === 1 ? "gap" : "gaps"}
            </span>
          )}
          {expanded ? (
            <ChevronUp className="size-3.5 text-[var(--w-ink-3)]" aria-hidden />
          ) : (
            <ChevronDown className="size-3.5 text-[var(--w-ink-3)]" aria-hidden />
          )}
        </button>

        <div className="flex items-center gap-2.5">
          {confidenceLabel && (
            <span className="t-meta capitalize">{confidenceLabel} confidence</span>
          )}
          {onShowTrail && (
            <button
              type="button"
              onClick={onShowTrail}
              className="text-[12px] font-semibold text-[var(--w-accent)] hover:underline cursor-pointer"
              data-testid={trailTestId ?? "glassbox-open-trail"}
            >
              Full chain of custody
            </button>
          )}
        </div>
      </div>

      {expanded && (
        <div className="mt-2.5 space-y-3 border-t border-[var(--w-line)]/80 pt-2.5">
          {/* 1. Sources Checked (N); then the card's full evidence when given */}
          <div className="space-y-1.5" data-testid="glassbox-sources">
            {(totalSources > 0 || !sourcesSlot) && (
              <p className="inline-flex items-center gap-1.5 text-[11.5px] font-semibold uppercase tracking-wide text-[var(--w-ink-3)]">
                <FileSearch className="size-3" aria-hidden />
                <span>{sourcesSlot ? `Links on this card (${totalSources})` : `Sources Checked (${totalSources})`}</span>
              </p>
            )}
            {sources.length > 0 ? (
              <div className="flex flex-wrap items-center gap-1.5" data-testid={sourcesTestId}>
                {sources.map((src) => (
                  <span
                    key={src.key}
                    className="inline-flex max-w-full items-center gap-1.5 rounded-[7px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 py-1 text-[12.5px]"
                  >
                    <span className="rounded bg-[var(--w-well)] px-1.5 py-0.5 text-[10.5px] font-semibold uppercase tracking-wide text-[var(--w-ink-3)]">
                      {src.kindLabel}
                    </span>
                    {src.onInspect ? (
                      <button
                        type="button"
                        onClick={src.onInspect}
                        className="max-w-[220px] truncate font-medium text-[var(--w-ink)] hover:text-[var(--w-accent)] cursor-pointer"
                        title={`Inspect ${src.label}`}
                      >
                        {src.label}
                      </button>
                    ) : src.appHref ? (
                      <Link
                        href={src.appHref}
                        className="inline-flex max-w-[220px] items-center gap-0.5 truncate font-medium text-[var(--w-accent)] hover:underline"
                        title={src.label}
                      >
                        <span className="truncate">{src.label}</span>
                        <ArrowUpRight className="size-3 shrink-0" aria-hidden />
                      </Link>
                    ) : (
                      <span className="max-w-[220px] truncate font-medium text-[var(--w-ink)]" title={src.label}>
                        {src.label}
                      </span>
                    )}
                    {src.extHref && (
                      <a
                        href={src.extHref}
                        target="_blank"
                        rel="noopener noreferrer"
                        className="inline-flex shrink-0 items-center gap-0.5 font-semibold text-[var(--w-accent)] hover:underline"
                        title={src.extLabel || `Open ${src.label}`}
                      >
                        <span>{src.extLabel || "Open"}</span>
                        <ExternalLink className="size-3" aria-hidden />
                      </a>
                    )}
                  </span>
                ))}
                {extraSourceCount > 0 && onShowTrail && (
                  <button
                    type="button"
                    onClick={onShowTrail}
                    className="text-[12px] font-medium text-[var(--w-ink-3)] hover:text-[var(--w-accent)] cursor-pointer"
                  >
                    +{extraSourceCount} more sources
                  </button>
                )}
              </div>
            ) : sourcesSlot ? null : (
              <p className="text-[12.5px] text-[var(--w-ink-3)]">
                No linked source documents recorded on this card yet.
              </p>
            )}
            {sourcesSlot && (
              <div className="space-y-1.5 pt-1" data-testid="glassbox-evidence">
                <p className="text-[11.5px] font-semibold uppercase tracking-wide text-[var(--w-ink-3)]">
                  Evidence, most relied on first
                </p>
                {sourcesSlot}
              </div>
            )}
          </div>

          {/* 2. Why This Recommendation + Alternatives considered / ruled out */}
          {(rationale.length > 0 || alternatives.length > 0) && (
            <div className="space-y-1.5" data-testid="glassbox-rationale">
              <p className="text-[11.5px] font-semibold uppercase tracking-wide text-[var(--w-ink-3)]">
                Why this recommendation
              </p>
              {rationale.length > 0 && (
                <ul className="space-y-1 text-[13.5px] leading-[20px] text-[var(--w-ink)]">
                  {rationale.map((line, i) => (
                    <li key={i} className="grid grid-cols-[12px_1fr] gap-1.5">
                      <span aria-hidden className="mt-[8px] size-[4px] rounded-full bg-[var(--w-accent)]" />
                      <span className="min-w-0">{renderText(line)}</span>
                    </li>
                  ))}
                </ul>
              )}
              {alternatives.length > 0 && (
                <div className="pt-1" data-testid="glassbox-alternatives">
                  <p className="text-[11.5px] font-medium text-[var(--w-ink-3)]">
                    Alternatives considered / ruled out
                  </p>
                  <ul className="mt-1 space-y-1 text-[12.5px] text-[var(--w-ink-2)]">
                    {alternatives.map((alt, i) => (
                      <li key={i} className="flex flex-wrap items-baseline gap-1.5">
                        <span className="rounded bg-[var(--w-canvas)] px-1.5 py-0.5 text-[10.5px] font-semibold uppercase text-[var(--w-ink-3)]">
                          {alt.status === "ruled_out"
                            ? "Ruled out"
                            : alt.status === "held_back"
                              ? "Held back"
                              : "Option"}
                        </span>
                        <span className="font-medium text-[var(--w-ink)]">{alt.label}</span>
                        {alt.detail && <span className="text-[var(--w-ink-2)]">- {renderText(alt.detail)}</span>}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}

          {/* 3. Unverified / Data Gaps (explicit amber callout — never buried!) */}
          {gaps.length > 0 ? (
            <div
              role="status"
              data-testid="glassbox-gaps"
              className="space-y-1 rounded-[9px] border border-[var(--w-amber)]/40 bg-[var(--w-amber-tint)] px-3 py-2 text-[13px] text-[var(--w-ink)]"
            >
              <p className="inline-flex items-center gap-1.5 text-[12px] font-semibold text-[var(--w-amber)]">
                <AlertTriangle className="size-3.5 shrink-0" aria-hidden />
                <span>Unverified / Data Gaps</span>
              </p>
              <ul className="space-y-1 pl-5 list-disc text-[12.5px] leading-[19px] text-[var(--w-ink)]">
                {gaps.map((g, i) => (
                  <li key={i}>{renderText(g)}</li>
                ))}
              </ul>
            </div>
          ) : totalSources > 0 ? (
            <p className="inline-flex items-center gap-1.5 text-[12px] text-[var(--w-green)]" data-testid="glassbox-verified-ok">
              <CheckCircle2 className="size-3.5 shrink-0" aria-hidden />
              <span>All cited sources checked with no unread gaps flagged.</span>
            </p>
          ) : null}

          {footerSlot}
        </div>
      )}
    </section>
  );
}
