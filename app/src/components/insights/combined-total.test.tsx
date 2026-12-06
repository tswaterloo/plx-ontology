import { render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { InsightInfo, InsightResult } from "@/lib/types";

const getCurrencyAudit = vi.fn();
vi.mock("@/lib/api", () => ({ getCurrencyAudit: (...a: unknown[]) => getCurrencyAudit(...a) }));

import { CombinedTotal } from "./combined-total";

const months = [
  { period: "2026-10", usd_amount: 688513.34, cad_amount: 637051.47, functional_cad: 1497693.15, exchange_rate_applied: 1.25, rate_source: "sage_invoice_exchange_rate", missing_rate_count: 0, missing_rate_usd: 0, invoice_count: 1, line_count: 1, hidden_line_count: 0, other_currency_totals: {}, margin_usd: 214793.08, margin_cad: 243068.49, margin_functional_cad: 511559.84, margin_missing_rate_usd: 0 },
  { period: "2026-11", usd_amount: 490964.95, cad_amount: 821661.03, functional_cad: 1435367.22, exchange_rate_applied: 1.25, rate_source: "sage_invoice_exchange_rate", missing_rate_count: 0, missing_rate_usd: 0, invoice_count: 1, line_count: 1, hidden_line_count: 0, other_currency_totals: {}, margin_usd: 78205.21, margin_cad: 280225.51, margin_functional_cad: 377982.02, margin_missing_rate_usd: 0 },
];
const item = (id: string) => ({ id: `measure_${id}`, title: id, measure: { id } }) as unknown as InsightInfo;
const result = (value: [string, string, string][]) => ({ columns: ["month", "revenue_currency", "value"], rows: value, row_count: value.length }) as unknown as InsightResult;
// December is the running month on 2026-12-02, so the card shows November against October
const rows: [string, string, string][] = [
  ["2026-10-01", "CAD", "637051.47"], ["2026-10-01", "USD", "688513.34"],
  ["2026-11-01", "CAD", "821661.03"], ["2026-11-01", "USD", "490964.95"],
  ["2026-12-01", "USD", "21409.20"],
];

describe("Insights combined total", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-02T17:00:00Z"));
    getCurrencyAudit.mockReset();
  });

  it("shows November revenue as one CAD total with its change and its parts", async () => {
    getCurrencyAudit.mockResolvedValue({ months });
    render(<CombinedTotal item={item("revenue")} data={result(rows)} />);
    await waitFor(() => expect(screen.getByTestId("combined-total")).toBeTruthy());
    expect(screen.getByTestId("combined-total")).toHaveTextContent("CA$1,435,367");
    expect(screen.getByTestId("combined-total")).toHaveTextContent("November");
    // one plain comparison, said with what it compares to
    expect(screen.getByTestId("combined-total-delta")).toHaveTextContent("Down 4% on October");
    // what the total is made of in one short line; each currency's change and the rate on hover
    expect(screen.getByTestId("combined-total-parts")).toHaveTextContent(/^CA\$821,661 \+ US\$490,965$/);
    expect(screen.getByTestId("combined-total-rate")).toHaveTextContent("US$ at 1.25, the Sage invoice rate");
    expect(screen.getByTestId("combined-total-parts")).toHaveAttribute("title", "CA$821,661 (+29%) + US$490,965 (−29%) (at 1.25, the Sage invoice rate)");
  });

  it("says so, with each currency still on the page, when the audit cannot be read", async () => {
    getCurrencyAudit.mockRejectedValue(new Error("down"));
    render(<CombinedTotal item={item("revenue")} data={result(rows)} />);
    await waitFor(() => expect(screen.getByTestId("combined-total-missing")).toBeTruthy());
  });

  it("is nothing for a measure with no combined total", () => {
    const { container } = render(<CombinedTotal item={item("orders_booked")} data={result(rows)} />);
    expect(container).toBeEmptyDOMElement();
    expect(getCurrencyAudit).not.toHaveBeenCalled();
  });
});
