import { render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { businessToday } from "@/lib/format";
import { recordHead } from "@/lib/record";
import { OrderLine } from "./parts";
import { doorNeededOf, isClosedOrderRecord } from "../object-view";
import type { BizPage, BizTable, ObjectPage } from "@/lib/types";

afterEach(() => vi.useRealTimers());

describe("an order's line", () => {
  it("names today as the business's day: 8 p.m. in Toronto is not yet tomorrow", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-11-10T01:00:00Z")); // 8 p.m. 9 Nov in Toronto
    expect(businessToday()).toBe("2026-11-09");
    render(<OrderLine ordered={Date.parse("2026-09-26T12:00:00Z")} needed={Date.parse("2026-10-17T12:00:00Z")} />);
    const line = screen.getByTestId("order-line");
    expect(line).toHaveTextContent("Today9 Nov");
    expect(line).not.toHaveTextContent("10 Nov");
  });

  it("draws the days late once on a page whose header already says them (read aloud only)", () => {
    const props = { ordered: Date.parse("2026-09-26T12:00:00Z"), needed: Date.parse("2026-10-17T12:00:00Z"), daysLate: 12 };
    const { rerender } = render(<OrderLine {...props} />);
    expect(screen.getByText("12 days late")).not.toHaveClass("sr-only");
    rerender(<OrderLine {...props} saidAbove />);
    expect(screen.getByText("12 days late")).toHaveClass("sr-only");
  });

  it("shows line-derived needed-by label cleanly when provided", () => {
    render(<OrderLine ordered={Date.parse("2026-03-28T12:00:00Z")} needed={Date.parse("2026-06-24T12:00:00Z")} neededLabel="Needed by (from lines)" />);
    const line = screen.getByTestId("order-line");
    expect(line).toHaveTextContent("Needed by (from lines)");
    expect(line).toHaveTextContent("24 Jun");
    expect(line).not.toHaveTextContent("Not on record");
  });

  it("derives PO needed-by date from door facts or earliest open line expected date", () => {
    const withFact = {
      kind: "purchase_order",
      title: "PO 106001",
      facts: [{ label: "Needed by (from lines)", value: { day: "2026-06-24" } }],
      sections: [],
      sources: [],
    } as unknown as BizPage;
    expect(doorNeededOf(withFact)).toEqual({ iso: "2026-06-24", fromLines: true });

    const withLinesOnly = {
      kind: "purchase_order",
      title: "PO 106001",
      facts: [],
      sections: [
        {
          key: "lines",
          title: "Lines",
          columns: ["Item", "Ordered", "Received", "Expected"],
          rows: [
            [{ text: "5159" }, { number: 18 }, { number: 18 }, { day: "2026-05-01" }],
            [{ text: "5302" }, { number: 25 }, { number: 0 }, { day: "2026-06-24" }],
            [{ text: "5303" }, { number: 10 }, { number: 0 }, { day: "2026-07-02" }],
          ],
          total: 3,
        },
      ],
      sources: [],
    } as unknown as BizPage;
    expect(doorNeededOf(withLinesOnly)).toEqual({ iso: "2026-06-24", fromLines: true });
  });

  it("never renders an active red days-late banner on a closed or fully received order", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-03T12:00:00Z"));
    render(
      <OrderLine
        ordered={Date.parse("2026-09-30T12:00:00Z")}
        needed={Date.parse("2026-10-21T12:00:00Z")}
        closed
      />,
    );
    const line = screen.getByTestId("order-line");
    expect(line).not.toHaveTextContent(/days?\s*late/i);
    expect(line.querySelector(".bg-late")).toBeNull();
  });

  it("detects closed, cancelled, and 100%-received orders cleanly", () => {
    const fullLine: BizTable = {
      key: "lines",
      title: "Lines",
      columns: ["Item", "Ordered", "Received"],
      rows: [[{ text: "CHEM-1", hidden: false }, { number: "20", hidden: false }, { number: "20", hidden: false }]],
      total: 1,
    };
    const partialLine: BizTable = {
      key: "lines",
      title: "Lines",
      columns: ["Item", "Ordered", "Received"],
      rows: [[{ text: "CHEM-1", hidden: false }, { number: "20", hidden: false }, { number: "5", hidden: false }]],
      total: 1,
    };
    expect(isClosedOrderRecord("Closed", null, null)).toBe(true);
    expect(isClosedOrderRecord("Complete", null, null)).toBe(true);
    expect(isClosedOrderRecord("Cancelled", null, null)).toBe(true);
    expect(isClosedOrderRecord("Open", null, fullLine)).toBe(true);
    expect(isClosedOrderRecord("Open", null, partialLine)).toBe(false);

    const closedPo = {
      object_id: 'PurchaseOrder:portal.app_purchase_order:{"id":"cmunen9vd97d74a3359"}',
      type: "PurchaseOrder",
      label: "PO100390",
      status: { state: "late", text: "Late by 43 days" },
      facts: [{ text: "Status: Closed", sources: [] }],
      related: [],
      conflicts: [],
    } as unknown as ObjectPage;
    const head = recordHead(closedPo);
    expect(head.badges.some((b) => b.status === "late")).toBe(false);
    expect(head.lead).toBe("Closed.");
  });

  it("renders a calm stale/historical status instead of bright red candy-cane on stale >120d 80%-received POs", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-03T12:00:00Z"));
    render(
      <OrderLine
        ordered={Date.parse("2026-01-10T12:00:00Z")}
        needed={Date.parse("2026-03-21T12:00:00Z")}
        daysLate={257}
        receivedPct={83}
      />,
    );
    const line = screen.getByTestId("order-line");
    expect(line).toHaveTextContent("Stale · 83% received · needs closing");
    expect(line.querySelector(".bg-late")).toBeNull();
  });

  it("handles impossible dates where needed_by precedes ordered without red candy-cane geometry", () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date("2026-12-03T12:00:00Z"));
    render(
      <OrderLine
        ordered={Date.parse("2026-05-10T12:00:00Z")}
        needed={Date.parse("2026-03-21T12:00:00Z")}
        daysLate={257}
      />,
    );
    const line = screen.getByTestId("order-line");
    expect(line).toHaveTextContent("Dates out of order · needs review");
    expect(line.querySelector(".bg-late")).toBeNull();
  });
});
