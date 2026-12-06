"use client";

import { kpiCompareText, kpiCompareTone, monthFigure } from "@/app/(w)/home-modules";
import { rateSourceCaption } from "@/components/ui/currency-audit-strip";
import { combinedFieldOf, combinedMonth, combinedParts, rateStatement, useCombinedAudit } from "@/lib/combined-money";
import type { InsightInfo, InsightResult } from "@/lib/types";

const TORONTO_MONTH = () => new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", timeZone: "America/Toronto" }).format(new Date()).slice(0, 7);
const monthWord = (key: string) => new Intl.DateTimeFormat("en-CA", { month: "long", timeZone: "UTC" }).format(new Date(`${key.slice(0, 7)}-01T00:00:00Z`));
const say = (v: number, cur: string) => {
  const out = new Intl.NumberFormat("en-CA", { style: "currency", currency: cur, maximumFractionDigits: 0 }).format(v);
  return cur === "CAD" ? out.replace(/^(-?)\$/, "$1CA$") : out;
};

/**
 * The month's revenue (or gross margin) of a measure kept per currency, as ONE total in CAD at the
 * rate each Sage invoice states, with what it is made of and each currency's own change. The same
 * server figures and the same month choice as the Home card. Says why when it cannot be shown.
 */
export function CombinedTotal({ item, data }: { item: InsightInfo; data: InsightResult }) {
  const field = combinedFieldOf(item.measure?.id);
  const audit = useCombinedAudit(field != null);
  if (!field) return null;
  const cols = data.columns ?? [];
  const vi = cols.indexOf("value"), mi = cols.indexOf("month"), ci = cols.findIndex((c) => /(^|_)currency$/.test(c));
  if (vi < 0 || mi < 0 || ci < 0) return null;
  const points = (data.rows ?? []).flatMap((r) => {
    const v = Number(r[vi]);
    const cur = String(r[ci] ?? "").trim();
    return Number.isFinite(v) && cur && /^\d{4}-\d{2}-01$/.test(String(r[mi] ?? "")) ? [{ currency: cur, month: String(r[mi]), value: v }] : [];
  });
  const mf = monthFigure(points, `${TORONTO_MONTH()}-01`);
  if (!mf) return null;
  if (audit.loading && !audit.data) return <p className="text-[13px] text-muted" data-testid="combined-total-loading">Adding the currencies together</p>;
  const c = audit.data ? combinedMonth(field, audit.data.months ?? [], mf.month, mf.prev?.month ?? null, say) : null;
  if (!c) {
    return (
      <p className="text-[13px] text-muted" data-testid="combined-total-missing">
        The total in CAD is not available now; each currency is shown on its own below.
      </p>
    );
  }
  const pct = mf.running || c.pct == null ? null : c.pct;
  const deltas = pct != null && c.prevMonth ? [{ pct, cur: null, vs: `vs ${monthWord(c.prevMonth)}` }] : [];
  const rate = rateStatement(c, rateSourceCaption);
  const compare = kpiCompareText(deltas);
  const tone = kpiCompareTone(deltas);
  // one number, one plain comparison, then what it is made of in one short line; the full sum with
  // each currency's own change is that line's hover text; the rate and its source are said on the page
  return (
    <div className="space-y-0.5" data-testid="combined-total">
      <p className="num text-[28px] leading-[34px] font-semibold tracking-[-0.02em]">{say(c.total, "CAD")}</p>
      <p className="text-[13px] text-muted">
        <span>{mf.running ? `So far in ${monthWord(c.month)}` : monthWord(c.month)}</span>
        {compare && (
          <span className={tone === "up" ? "font-medium text-ok" : tone === "down" ? "font-medium text-late" : "font-medium"} data-testid="combined-total-delta">{` · ${compare}`}</span>
        )}
      </p>
      <p className="num text-[12.5px] leading-[17px] text-muted" data-testid="combined-total-parts" title={combinedParts(c, say, rateSourceCaption)}>
        {c.parts.map((x) => say(x.value, x.currency)).join(" + ")}
      </p>
      {rate && <p className="text-[12.5px] leading-[17px] text-muted" data-testid="combined-total-rate">{rate}</p>}
      {c.leftOut.map((w) => <p key={w} className="text-[12.5px] leading-[17px] text-muted">{w}</p>)}
    </div>
  );
}
