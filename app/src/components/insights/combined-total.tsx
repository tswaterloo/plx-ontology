"use client";

import { monthFigure } from "@/app/(w)/home-modules";
import { rateSourceCaption } from "@/components/ui/currency-audit-strip";
import { combinedFieldOf, combinedMonth, combinedParts, useCombinedAudit } from "@/lib/combined-money";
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
  const pct = mf.running || c.pct == null ? null : Math.round(c.pct);
  return (
    <div className="space-y-0.5" data-testid="combined-total">
      <p className="flex flex-wrap items-baseline gap-x-2">
        <span className="num text-[26px] leading-8 font-bold tracking-[-0.02em]">{say(c.total, "CAD")}</span>
        <span className="text-[13px] text-muted">total in {monthWord(c.month)}</span>
        {pct != null && c.prevMonth && (
          <span className="num text-[13px] font-semibold" title={`${pct > 0 ? "up" : pct < 0 ? "down" : "no change"} ${Math.abs(pct)}% vs ${monthWord(c.prevMonth)}`} data-testid="combined-total-delta">
            {pct > 0 ? "+" : pct < 0 ? "−" : ""}{Math.abs(pct)}% vs {monthWord(c.prevMonth)}
          </span>
        )}
      </p>
      <p className="text-[12.5px] leading-[17px] text-muted" data-testid="combined-total-parts">{combinedParts(c, say, rateSourceCaption)}</p>
      {c.leftOut.map((w) => <p key={w} className="text-[12.5px] leading-[17px] text-muted">{w}</p>)}
    </div>
  );
}
