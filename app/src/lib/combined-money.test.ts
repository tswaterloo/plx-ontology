import { describe, expect, it } from "vitest";
import { rateSourceCaption } from "@/components/ui/currency-audit-strip";
import { combinedFieldOf, combinedMonth, combinedParts, rateStatement } from "@/lib/combined-money";
import type { CurrencyAuditBucketModel } from "@/lib/types";

const say = (v: number, cur: string) => {
  const out = new Intl.NumberFormat("en-CA", { style: "currency", currency: cur, maximumFractionDigits: 0 }).format(v);
  return cur === "CAD" ? out.replace(/^(-?)\$/, "$1CA$") : out;
};

// October and November 2026 as the database holds them (non-pilot Sage invoice lines; USD at each
// invoice's stated rate, 1.25 on every invoice of both months).
const bucket = (o: Partial<CurrencyAuditBucketModel>): CurrencyAuditBucketModel => ({
  period: "2026-11", usd_amount: 0, cad_amount: 0, functional_cad: 0, exchange_rate_applied: 1.25, rate_source: "sage_invoice_exchange_rate",
  missing_rate_count: 0, missing_rate_usd: 0, invoice_count: 0, line_count: 0, hidden_line_count: 0, other_currency_totals: {},
  margin_usd: 0, margin_cad: 0, margin_functional_cad: 0, margin_missing_rate_usd: 0, margin_unknown_cost_cad: 0, margin_unknown_cost_usd: 0, ...o,
});
const OCT = bucket({ period: "2026-10", usd_amount: 688513.34, cad_amount: 637051.47, functional_cad: 1497693.15, margin_usd: 214793.08, margin_cad: 243068.49, margin_functional_cad: 511559.84 });
const NOV = bucket({ period: "2026-11", usd_amount: 490964.95, cad_amount: 821661.03, functional_cad: 1435367.22, margin_usd: 78205.21, margin_cad: 280225.51, margin_functional_cad: 377982.02 });

describe("combined money per month", () => {
  it("states November revenue as one CAD total, its change, and what it is made of", () => {
    const c = combinedMonth("revenue", [OCT, NOV], "2026-11-01", "2026-10-01", say)!;
    expect(say(c.total, "CAD")).toBe("CA$1,435,367");
    expect(c.pct!).toBeCloseTo(-4.17, 1);
    expect(c.parts.map((p) => p.currency)).toEqual(["CAD", "USD"]);
    expect(combinedParts(c, say, rateSourceCaption)).toBe("CA$821,661 (+29%) + US$490,965 (−29%) (at 1.25, the Sage invoice rate)");
    expect(c.leftOut).toEqual([]);
  });

  it("states gross margin per currency and combined, not the USD margin alone", () => {
    const c = combinedMonth("margin", [OCT, NOV], "2026-11-01", "2026-10-01", say)!;
    expect(say(c.total, "CAD")).toBe("CA$377,982");
    expect(c.pct!).toBeCloseTo(-26.1, 1);
    expect(combinedParts(c, say, rateSourceCaption)).toContain("US$78,205 (−64%)");
  });

  it("says what the total leaves out: USD without a stated rate, another currency", () => {
    const odd = bucket({ usd_amount: 1000, cad_amount: 500, functional_cad: 500, missing_rate_usd: 1000, other_currency_totals: { EUR: 250 } });
    const c = combinedMonth("revenue", [odd], "2026-11-01", null, say)!;
    expect(c.leftOut.join(" | ")).toContain("US$1,000 has no exchange rate");
    expect(c.leftOut.join(" | ")).toContain("250 in EUR is not converted");
  });

  it("names the rate and where it comes from, only when a USD part was converted", () => {
    const c = combinedMonth("revenue", [OCT, NOV], "2026-11-01", "2026-10-01", say)!;
    expect(rateStatement(c, rateSourceCaption)).toBe("US$ at 1.25, the Sage invoice rate");
    const cadOnly = combinedMonth("revenue", [bucket({ cad_amount: 100, functional_cad: 100 })], "2026-11-01", null, say)!;
    expect(rateStatement(cadOnly, rateSourceCaption)).toBeNull();
  });

  it("says how much of the margin month's sales has no cost stated, and leaves it out of the margin", () => {
    const b = bucket({ margin_cad: 100, margin_functional_cad: 100, margin_unknown_cost_cad: 44000, margin_unknown_cost_usd: 500 });
    const c = combinedMonth("margin", [b], "2026-11-01", null, say)!;
    expect(c.leftOut.join(" | ")).toContain("Margin is on invoiced lines, before credit notes");
    expect(c.leftOut.join(" | ")).toContain("CA$44,000 + US$500 of sales on lines with no recorded cost is not in the margin");
    expect(combinedMonth("revenue", [b], "2026-11-01", null, say)!.leftOut).toEqual([]);   // revenue nets the credits: nothing left out
  });

  it("has no margin total when the server did not state it, never a 0 in its place", () => {
    const old = { ...NOV } as Partial<CurrencyAuditBucketModel>;
    delete old.margin_functional_cad;
    expect(combinedMonth("margin", [old as CurrencyAuditBucketModel], "2026-11-01", null, say)).toBeNull();
    expect(combinedMonth("revenue", [old as CurrencyAuditBucketModel], "2026-11-01", null, say)).not.toBeNull();
  });

  it("has no total for a month the audit does not hold (the caller says so, never a guess)", () => {
    expect(combinedMonth("revenue", [OCT], "2026-11-01", "2026-10-01", say)).toBeNull();
  });

  it("only revenue and gross margin have a combined total; any other measure id has none", () => {
    expect(combinedFieldOf("revenue")).toBe("revenue");
    expect(combinedFieldOf("gross_margin")).toBe("margin");
    expect(combinedFieldOf("orders_booked")).toBeNull();
    expect(combinedFieldOf("toString")).toBeNull();
    expect(combinedFieldOf(undefined)).toBeNull();
  });
});
