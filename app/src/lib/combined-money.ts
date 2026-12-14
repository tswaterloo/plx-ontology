import { useLoad } from "@/app/(main)/live";
import { getCurrencyAudit } from "@/lib/api";
import type { CurrencyAuditBucketModel } from "@/lib/types";
import { viewingAs } from "@/lib/view-as";

/**
 * A money measure kept per currency (revenue, gross margin) as one total in the home currency
 * (CAD): each USD amount at the exchange rate its own Sage invoice states (the same method and
 * the same server computation as the year-to-date strip under the Home header, never today's
 * market rate). The measure id names which of the audit's figures it is.
 */
export type CombinedField = "revenue" | "margin";
export const COMBINED_BY_MEASURE: Readonly<Record<string, CombinedField>> = {
  revenue: "revenue",
  gross_margin: "margin",
};

export function combinedFieldOf(measureId: string | null | undefined): CombinedField | null {
  return measureId && Object.prototype.hasOwnProperty.call(COMBINED_BY_MEASURE, measureId) ? COMBINED_BY_MEASURE[measureId] : null;
}

export interface CombinedPart {
  currency: string;
  value: number;
  prev: number | null;
  /** this currency's own change against the month before; null when that month had none */
  pct: number | null;
}

export interface CombinedMonth {
  /** "YYYY-MM" */
  month: string;
  prevMonth: string | null;
  total: number;
  prevTotal: number | null;
  pct: number | null;
  parts: CombinedPart[];
  /** the rate the USD part was converted at (weighted over the month's invoices) */
  rate: number | null;
  rateSource: string;
  /** what the total leaves out, in words (an amount with no stated invoice rate, another currency) */
  leftOut: string[];
  /** the totals of the months up to this one, oldest first (at most 12) */
  series: number[];
}

type Bucket = CurrencyAuditBucketModel;
const num = (v: number | null | undefined) => (typeof v === "number" && Number.isFinite(v) ? v : 0);

const has = (...v: unknown[]) => v.every((x) => typeof x === "number" && Number.isFinite(x));

/** The month's figures for ``field``; null when the server did not state them (an older server
 *  without the margin fields): never a 0 standing for a figure that was not sent. */
function figures(b: Bucket, field: CombinedField) {
  if (field === "revenue") {
    return has(b.usd_amount, b.cad_amount, b.functional_cad)
      ? { usd: num(b.usd_amount), cad: num(b.cad_amount), total: num(b.functional_cad), missing: num(b.missing_rate_usd) } : null;
  }
  return has(b.margin_usd, b.margin_cad, b.margin_functional_cad)
    ? { usd: num(b.margin_usd), cad: num(b.margin_cad), total: num(b.margin_functional_cad), missing: num(b.margin_missing_rate_usd) } : null;
}

const pctOf = (now: number, before: number | null) => (before != null && before !== 0 ? ((now - before) / Math.abs(before)) * 100 : null);

/** The one month, as the card shows it. null when the audit holds no such month (the caller then
 *  keeps the per-currency figure and says the combined total is not available). */
export function combinedMonth(
  field: CombinedField,
  months: readonly Bucket[],
  month: string,
  prevMonth: string | null,
  say: (v: number, currency: string) => string,
): CombinedMonth | null {
  const at = new Map(months.map((b) => [b.period.slice(0, 7), b]));
  const now = at.get(month.slice(0, 7));
  if (!now) return null;
  const before = prevMonth ? at.get(prevMonth.slice(0, 7)) ?? null : null;
  const f = figures(now, field);
  if (!f) return null;
  const g = before ? figures(before, field) : null;
  const leftOut: string[] = [];
  if (f.missing !== 0) leftOut.push(`${say(f.missing, "USD")} has no exchange rate on its invoice and is not in the total`);
  if (field === "margin") {
    leftOut.push("Margin is on invoiced lines, before credit notes (a credit note states no cost)");
    const cad = num(now.margin_unknown_cost_cad), usd = num(now.margin_unknown_cost_usd);
    const said = [cad !== 0 ? say(cad, "CAD") : null, usd !== 0 ? say(usd, "USD") : null].filter(Boolean).join(" + ");
    if (said) leftOut.push(`${said} of sales on lines with no recorded cost is not in the margin`);
  }
  if (field === "revenue") {
    for (const [cur, v] of Object.entries(now.other_currency_totals ?? {})) {
      if (v) leftOut.push(`${say(v, cur)} in ${cur} is not converted and is not in the total`);
    }
  }
  const parts: CombinedPart[] = [
    { currency: "CAD", value: f.cad, prev: g ? g.cad : null, pct: pctOf(f.cad, g ? g.cad : null) },
    { currency: "USD", value: f.usd, prev: g ? g.usd : null, pct: pctOf(f.usd, g ? g.usd : null) },
  ].filter((p) => p.value !== 0 || (p.prev ?? 0) !== 0);
  const upTo = [...at.keys()].sort().filter((k) => k <= month.slice(0, 7)).slice(-12);
  return {
    month: month.slice(0, 7),
    prevMonth: before ? prevMonth!.slice(0, 7) : null,
    total: f.total,
    prevTotal: g ? g.total : null,
    pct: pctOf(f.total, g ? g.total : null),
    parts,
    rate: now.exchange_rate_applied ?? null,
    rateSource: now.rate_source,
    leftOut,
    series: upTo.flatMap((k) => { const x = figures(at.get(k)!, field); return x ? [x.total] : []; }),
  };
}

export function rateText(rate: number | null): string | null {
  if (rate == null || !Number.isFinite(rate) || rate <= 0) return null;
  return String(Number(rate.toFixed(4)));
}

const signed = (p: number) => {
  const r = Math.round(p);
  return `${r > 0 ? "+" : r < 0 ? "−" : ""}${Math.abs(r)}%`;
};

/** Where the converted total's rate comes from, said on the card itself: "US$ at <the stated rate>, the Sage invoice rate";
 *  null when nothing was converted or no rate is stated (the total then names no rate it does not have). */
export function rateStatement(c: CombinedMonth, caption: (source: string) => string): string | null {
  const rate = rateText(c.rate);
  if (!rate || !c.parts.some((p) => p.currency === "USD")) return null;
  return `US$ at ${rate}, the ${caption(c.rateSource).replace(/^Invoice/, "invoice")}`;
}

/** "CA$821,661 (+29%) + US$490,965 (−29%) (at 1.25, the Sage invoice rate)": what the total is made of. */
export function combinedParts(c: CombinedMonth, say: (v: number, currency: string) => string, caption: (source: string) => string): string {
  const sum = c.parts.map((p) => `${say(p.value, p.currency)}${p.pct != null ? ` (${signed(p.pct)})` : ""}`).join(" + ");
  const rate = rateText(c.rate);
  const usd = c.parts.some((p) => p.currency === "USD");
  const how = usd && rate ? ` (at ${rate}, the ${caption(c.rateSource).replace(/^Invoice/, "invoice")})` : "";
  return `${sum}${how}`;
}

/** The audit's months (the same server figures as the year-to-date strip under the Home header),
 *  a year back to the open month, read as the person (or the person they are viewing as). */
export function useCombinedAudit(enabled: boolean) {
  const vaKey = viewingAs()?.key ?? "";
  return useLoad(async (signal) => {
    if (!enabled) return null;
    const now = new Date();
    const since = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() - 13, 1)).toISOString().slice(0, 10);
    const until = new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth() + 1, 1)).toISOString().slice(0, 10);
    return await getCurrencyAudit({ since, until }, signal);
  }, [enabled, vaKey]);
}
