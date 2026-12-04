import * as React from "react";
import { cn } from "@/lib/cn";
import { formatDate } from "@/lib/format";
import type {
  LearningHealthResponse,
  LearningScoreBucket,
  PromotionGateModel,
  RoutineHealthSummary,
} from "@/lib/types";

export interface LearningHealthData {
  status: "ok" | "not_measured";
  scope?: "me" | "company";
  can_view_company?: boolean;
  schema_version?: string | null;
  as_of?: string | null;
  window_days?: number | null;
  metrics?: Partial<LearningScoreBucket> | null;
  promotion_gate?: Partial<PromotionGateModel> | null;
  routines?: Partial<RoutineHealthSummary> | null;
  people_measured?: number | null;
  unmatched_real_acts?: number | null;
  not_measured_reasons?: string[] | null;
}

export interface LearningHealthCardProps {
  /** Measured learning payload from GET /api/assist/learning-health. */
  data: LearningHealthResponse | LearningHealthData | null | undefined;
  /** Render a calm loading state while fetching. */
  loading?: boolean;
  /** Optional card title override. */
  title?: string;
  /** Compact padding for embedded panels. */
  compact?: boolean;
  /** Optional scope switch handler when can_view_company is true. */
  onScopeChange?: (scope: "me" | "company") => void;
  className?: string;
}

const INT_FMT = new Intl.NumberFormat("en-US");

function fmtInt(value: number | null | undefined): string {
  const n = typeof value === "number" && Number.isFinite(value) ? Math.max(0, Math.round(value)) : 0;
  return INT_FMT.format(n);
}

function fmtPercent(rate: number | null | undefined): string | null {
  if (typeof rate !== "number" || !Number.isFinite(rate)) return null;
  return `${(rate * 100).toFixed(1)}%`;
}

function formatAnticipationLine(metrics: Partial<LearningScoreBucket>): string {
  const anticipated = metrics.anticipated_acts ?? 0;
  const real = metrics.real_acts ?? 0;
  if (real <= 0) return "0 of 0";
  const rate =
    typeof metrics.anticipation_rate === "number" && Number.isFinite(metrics.anticipation_rate)
      ? metrics.anticipation_rate
      : anticipated / real;
  const pct = fmtPercent(rate);
  return pct ? `${fmtInt(anticipated)} of ${fmtInt(real)} — ${pct}` : `${fmtInt(anticipated)} of ${fmtInt(real)}`;
}

function formatMatchCount(matched: number | null | undefined, total: number | null | undefined): string {
  return `${fmtInt(matched)} of ${fmtInt(total)}`;
}

function formatReasonLabel(reason: string): string {
  switch (reason) {
    case "nightly_score_missing":
      return "Nightly score snapshot has not run yet";
    case "nightly_score_unreadable":
      return "Nightly score snapshot could not be read";
    case "no_activity_for_reader":
      return "No measured Assist activity in this window yet";
    case "write_journal_unreadable":
      return "Decision journal unavailable for this window";
    case "no_pg_dsn":
      return "Database connection unavailable during last score run";
    default:
      return reason.replace(/_/g, " ");
  }
}

function formatAsOfDate(asOf: string | null | undefined): string | null {
  if (!asOf) return null;
  const formatted = formatDate(asOf);
  return formatted || formatDate(asOf.slice(0, 10)) || null;
}

/**
 * Reusable card showing honest measured Assist learning, anticipation, promotion-gate,
 * and mined routine metrics from GET /api/assist/learning-health.
 */
export function LearningHealthCard({
  data,
  loading = false,
  title = "Learning & Anticipation Health",
  compact = false,
  onScopeChange,
  className,
}: LearningHealthCardProps) {
  if (loading && !data) {
    return (
      <section
        data-testid="learning-health-card"
        data-status="loading"
        className={cn(
          "rounded-lg border border-border bg-surface text-fg",
          compact ? "p-3" : "p-4",
          className,
        )}
      >
        <div className="flex items-center justify-between gap-2">
          <h3 className="text-sm font-semibold text-fg">{title}</h3>
          <span className="text-meta text-muted">Loading...</span>
        </div>
        <p className="mt-2 text-xs text-muted">Reading measured anticipation and routine counts...</p>
      </section>
    );
  }

  const scope = data?.scope === "company" ? "company" : "me";
  const canViewCompany = Boolean(data?.can_view_company);
  const routines = data?.routines ?? null;
  const reasons = (data?.not_measured_reasons ?? []).filter((r): r is string => Boolean(r && r.trim()));
  const asOfLabel = formatAsOfDate(data?.as_of);
  const windowLabel =
    typeof data?.window_days === "number" && data.window_days > 0
      ? `Last ${data.window_days} days`
      : null;

  if (!data || data.status !== "ok") {
    return (
      <section
        data-testid="learning-health-card"
        data-status="not_measured"
        className={cn(
          "rounded-lg border border-border bg-surface text-fg",
          compact ? "p-3" : "p-4",
          className,
        )}
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-2">
            <h3 className="text-sm font-semibold text-fg">{title}</h3>
            <span
              data-testid="learning-health-not-measured"
              className="rounded border border-border bg-bg px-1.5 py-0.5 text-[11px] font-medium text-muted"
            >
              Not measured yet
            </span>
          </div>
          {canViewCompany && onScopeChange ? (
            <div className="inline-flex items-center gap-0.5 rounded-md border border-border bg-bg p-0.5 text-[11px]">
              <button
                type="button"
                data-testid="learning-health-scope-me"
                onClick={() => onScopeChange("me")}
                className={cn(
                  "rounded px-2 py-0.5 font-medium cursor-pointer",
                  scope === "me" ? "bg-fg text-bg" : "text-muted hover:text-fg",
                )}
              >
                Yours
              </button>
              <button
                type="button"
                data-testid="learning-health-scope-company"
                onClick={() => onScopeChange("company")}
                className={cn(
                  "rounded px-2 py-0.5 font-medium cursor-pointer",
                  scope === "company" ? "bg-fg text-bg" : "text-muted hover:text-fg",
                )}
              >
                Company
              </button>
            </div>
          ) : null}
        </div>

        <p className="mt-2 text-xs text-muted">
          {reasons.length > 0
            ? reasons.map(formatReasonLabel).join(". ") + "."
            : "Anticipation and match scores have not been measured yet."}
        </p>

        {routines?.available ? (
          <div
            data-testid="learning-health-routines"
            className="mt-3 rounded-md border border-border bg-bg px-3 py-2 text-xs"
          >
            <span className="font-medium text-muted">Mined routines: </span>
            <span className="num font-semibold text-fg">
              {fmtInt(routines.total_candidates)} candidates · {fmtInt(routines.promoted_count)} promoted
            </span>
            <span className="ml-2 text-muted">
              ({fmtInt(routines.chain_count)} chain · {fmtInt(routines.clock_count)} clock)
            </span>
          </div>
        ) : null}
      </section>
    );
  }

  const metrics: Partial<LearningScoreBucket> = data.metrics ?? {};
  const gate: Partial<PromotionGateModel> = data.promotion_gate ?? {};
  const minJudged = gate.min_judged ?? 15;
  const minAcceptPct = Math.round((gate.min_accept_rate ?? 0.9) * 100);
  const judgedTotal = gate.judged_total ?? metrics.judged_total ?? 0;
  const acceptRate = gate.accept_unchanged_rate ?? metrics.accept_unchanged_rate ?? null;
  const eligible = Boolean(gate.eligible ?? metrics.promotion_eligible);

  let gateStatusText = "0 judged — shadow mode";
  if (judgedTotal > 0) {
    const pctText = fmtPercent(acceptRate) ?? "0.0%";
    gateStatusText = eligible
      ? `${fmtInt(judgedTotal)} judged · ${pctText} unchanged — eligible`
      : `${fmtInt(judgedTotal)} judged · ${pctText} unchanged — shadow mode`;
  }

  return (
    <section
      data-testid="learning-health-card"
      data-status="ok"
      className={cn(
        "rounded-lg border border-border bg-surface text-fg",
        compact ? "p-3" : "p-4",
        className,
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-baseline gap-2">
          <h3 className="text-sm font-semibold text-fg">{title}</h3>
          <span className="text-meta text-muted">
            {[
              scope === "company" ? "Company totals" : "Your activity",
              windowLabel,
              asOfLabel ? `as of ${asOfLabel}` : null,
            ]
              .filter(Boolean)
              .join(" · ")}
          </span>
        </div>

        {canViewCompany && onScopeChange ? (
          <div className="inline-flex items-center gap-0.5 rounded-md border border-border bg-bg p-0.5 text-[11px]">
            <button
              type="button"
              data-testid="learning-health-scope-me"
              onClick={() => onScopeChange("me")}
              className={cn(
                "rounded px-2 py-0.5 font-medium cursor-pointer",
                scope === "me" ? "bg-fg text-bg" : "text-muted hover:text-fg",
              )}
            >
              Yours
            </button>
            <button
              type="button"
              data-testid="learning-health-scope-company"
              onClick={() => onScopeChange("company")}
              className={cn(
                "rounded px-2 py-0.5 font-medium cursor-pointer",
                scope === "company" ? "bg-fg text-bg" : "text-muted hover:text-fg",
              )}
            >
              Company
            </button>
          </div>
        ) : null}
      </div>

      <dl className="mt-3 grid grid-cols-1 gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
        <div
          data-testid="learning-health-anticipation"
          className="rounded-md border border-border bg-bg px-3 py-2"
        >
          <dt className="text-meta font-medium text-muted">Anticipation rate</dt>
          <dd className="num mt-1 text-sm font-semibold text-fg">
            {formatAnticipationLine(metrics)}
          </dd>
          <p className="mt-0.5 text-[11px] text-muted">
            Prepared before action taken
          </p>
        </div>

        <div
          data-testid="learning-health-matches"
          className="rounded-md border border-border bg-bg px-3 py-2"
        >
          <dt className="text-meta font-medium text-muted">Action &amp; Recipient match</dt>
          <dd className="mt-1 space-y-0.5 text-xs">
            <div data-testid="learning-health-action-match" className="flex items-baseline justify-between gap-2">
              <span className="text-muted">Action match</span>
              <span className="num font-semibold text-fg">
                {formatMatchCount(metrics.kind_matched, metrics.kind_total)}
              </span>
            </div>
            <div data-testid="learning-health-recipient-match" className="flex items-baseline justify-between gap-2">
              <span className="text-muted">Recipient match</span>
              <span className="num font-semibold text-fg">
                {formatMatchCount(metrics.recipient_matched, metrics.recipient_total)}
              </span>
            </div>
          </dd>
        </div>

        <div
          data-testid="learning-health-promotion"
          className="rounded-md border border-border bg-bg px-3 py-2"
        >
          <dt className="text-meta font-medium text-muted">Promotion gate</dt>
          <dd
            className={cn(
              "num mt-1 text-sm font-semibold",
              eligible ? "text-ok" : "text-fg",
            )}
          >
            {gateStatusText}
          </dd>
          <p className="mt-0.5 text-[11px] text-muted">
            Gate: &gt;= {minJudged} judged &amp; &gt;= {minAcceptPct}% accept-unchanged
          </p>
        </div>

        <div
          data-testid="learning-health-routines"
          className="rounded-md border border-border bg-bg px-3 py-2"
        >
          <dt className="text-meta font-medium text-muted">Mined routines</dt>
          {routines?.available ? (
            <>
              <dd className="num mt-1 text-sm font-semibold text-fg">
                {fmtInt(routines.total_candidates)} candidates · {fmtInt(routines.promoted_count)} promoted
              </dd>
              <p className="mt-0.5 text-[11px] text-muted">
                {fmtInt(routines.chain_count)} chain · {fmtInt(routines.clock_count)} clock
              </p>
            </>
          ) : (
            <>
              <dd className="mt-1 text-sm font-semibold text-muted">Not measured yet</dd>
              <p className="mt-0.5 text-[11px] text-muted">Routine store unavailable</p>
            </>
          )}
        </div>
      </dl>

      {reasons.length > 0 ? (
        <p
          data-testid="learning-health-notes"
          className="mt-2.5 border-t border-border/60 pt-2 text-[11px] text-muted"
        >
          Note: {reasons.map(formatReasonLabel).join(" · ")}
        </p>
      ) : null}
    </section>
  );
}
