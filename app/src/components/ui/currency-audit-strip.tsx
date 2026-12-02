import * as React from "react";
import { cn } from "@/lib/cn";

export interface CurrencyAuditBucketData {
  period: string;
  usd_amount: number;
  cad_amount: number;
  functional_cad: number;
  exchange_rate_applied: number | null;
  rate_source: string;
  missing_rate_count: number;
  missing_rate_usd?: number;
  invoice_count?: number;
  line_count?: number;
  hidden_line_count?: number;
  other_currency_totals?: Record<string, number>;
}

export interface CurrencyAuditStripProps {
  /** Period totals to render in exact display order: USD | CAD | Functional CAD. */
  bucket: CurrencyAuditBucketData;
  /** Optional heading label such as "2026 YTD" or "2026-11". */
  label?: string;
  /** Compact single-row density for headers and table toolbars. */
  compact?: boolean;
  className?: string;
}

const MONEY_FMT = new Intl.NumberFormat("en-US", {
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function formatMoney(amount: number): string {
  const abs = MONEY_FMT.format(Math.abs(amount));
  return amount < 0 ? `-$${abs}` : `$${abs}`;
}

function formatFxRate(rate: number | null): string | null {
  if (rate === null || !Number.isFinite(rate) || rate <= 0) return null;
  return rate.toFixed(4);
}

export function rateSourceCaption(source: string): string {
  switch (source) {
    case "sage_invoice_exchange_rate":
      return "Sage invoice rate";
    case "erp_invoice_exchange_rate":
      return "ERP invoice rate";
    case "invoice_exchange_rate":
      return "Invoice rate";
    case "missing":
      return "FX rate unavailable";
    default:
      return "No USD conversion";
  }
}

/**
 * Reusable dual-currency numbers audit strip displaying exact figures in
 * required order: USD | CAD | Functional CAD (FX 1.xxxx).
 */
export function CurrencyAuditStrip({
  bucket,
  label,
  compact = false,
  className,
}: CurrencyAuditStripProps) {
  const fxText = formatFxRate(bucket.exchange_rate_applied);
  const missingCount = bucket.missing_rate_count ?? 0;
  const missingUsd = bucket.missing_rate_usd ?? 0;
  const hiddenLines = bucket.hidden_line_count ?? 0;
  const otherEntries = Object.entries(bucket.other_currency_totals ?? {}).filter(
    ([, amt]) => amt !== 0,
  );

  return (
    <div
      data-testid="currency-audit-strip"
      className={cn(
        "rounded-lg border border-border bg-surface text-fg",
        compact ? "px-3 py-2" : "px-4 py-3",
        className,
      )}
    >
      <div className="flex flex-wrap items-baseline justify-between gap-x-6 gap-y-2">
        {label ? (
          <span className="text-meta font-medium text-muted" data-testid="currency-audit-label">
            {label}
          </span>
        ) : null}

        <dl
          className={cn(
            "flex flex-wrap items-baseline gap-y-1.5",
            compact ? "gap-x-4" : "gap-x-6",
          )}
        >
          <div className="flex items-baseline gap-1.5" data-testid="currency-audit-usd">
            <dt className="text-meta font-medium text-muted">USD</dt>
            <dd className={cn("num font-semibold text-fg", compact ? "text-sm" : "text-base")}>
              {formatMoney(bucket.usd_amount)}
            </dd>
          </div>

          <span aria-hidden="true" className="hidden text-muted/40 sm:inline">
            |
          </span>

          <div className="flex items-baseline gap-1.5" data-testid="currency-audit-cad">
            <dt className="text-meta font-medium text-muted">CAD</dt>
            <dd className={cn("num font-semibold text-fg", compact ? "text-sm" : "text-base")}>
              {formatMoney(bucket.cad_amount)}
            </dd>
          </div>

          <span aria-hidden="true" className="hidden text-muted/40 sm:inline">
            |
          </span>

          <div className="flex flex-wrap items-baseline gap-1.5" data-testid="currency-audit-functional">
            <dt className="text-meta font-medium text-muted">Functional CAD</dt>
            <dd className={cn("num font-semibold text-fg", compact ? "text-sm" : "text-base")}>
              {formatMoney(bucket.functional_cad)}
            </dd>
            <span className="text-meta text-muted" data-testid="currency-audit-fx">
              {fxText
                ? `(FX ${fxText} · ${rateSourceCaption(bucket.rate_source)})`
                : `(${rateSourceCaption(bucket.rate_source)})`}
            </span>
          </div>
        </dl>
      </div>

      {(missingCount > 0 || hiddenLines > 0 || otherEntries.length > 0) ? (
        <div
          className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 border-t border-border/60 pt-1.5 text-meta text-muted"
          data-testid="currency-audit-notes"
        >
          {missingCount > 0 ? (
            <span data-testid="currency-audit-missing-fx">
              {missingCount} USD {missingCount === 1 ? "line" : "lines"}
              {missingUsd > 0 ? ` (${formatMoney(missingUsd)} USD)` : ""} left out of Functional CAD (no invoice FX rate)
            </span>
          ) : null}
          {hiddenLines > 0 ? (
            <span>
              {hiddenLines} {hiddenLines === 1 ? "line" : "lines"} hidden by access scope
            </span>
          ) : null}
          {otherEntries.length > 0 ? (
            <span>
              Other currencies:{" "}
              {otherEntries.map(([cur, amt]) => `${cur} ${formatMoney(amt)}`).join(", ")}
            </span>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
