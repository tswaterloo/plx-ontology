import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { Answer } from "@/lib/types";
import { AskDisplaySwitcher, deriveChart, extractTable } from "./ask-display-switcher";

const SAMPLE_ANSWER = {
  answer_id: "ans-1",
  conversation_id: "conv-1",
  direct_answer: "Three purchase orders are late across two suppliers.",
  latency_ms: 120,
  freshness: { status: "live", summary: "Current" },
  hidden: { count: 0, label: "" },
  cited: [
    {
      about: "Late open purchase orders",
      as_of: "2026-11-28T10:00:00Z",
      query: "SELECT po_number, supplier, expected_date, open_amount FROM bc.purchase_orders",
      records: 3,
      columns: ["po_number", "supplier", "expected_date", "open_amount"],
      rows: [
        ["PO-1042", "Maple Labs", "2026-11-18", "4200"],
        ["PO-1010", "Cedar Packaging", "2026-11-12", "1850"],
        ["PO-1099", "Maple Labs", "2026-11-25", "9100"],
      ],
    },
  ],
  facts: [
    {
      text: "PO-1010 slipped from 2026-11-12 due to bottle resin shortage.",
      sources: [
        {
          system: "Email",
          label: "Supplier delay thread",
          handle: "graph-mail://m1@1",
          open_url: "/source?handle=graph-mail%3A%2F%2Fm1%401",
        },
      ],
    },
  ],
  subjects: [
    {
      object_id: "PurchaseOrder:bc:PO-1042",
      type: "PurchaseOrder",
      label: "PO-1042",
      open_url: "/object/PurchaseOrder/PO-1042",
    },
  ],
} as unknown as Answer;

describe("AskDisplaySwitcher", () => {
  it("switches smoothly across Brief, Table, Chart, Cards, Timeline, and Evidence", async () => {
    render(<AskDisplaySwitcher answer={SAMPLE_ANSWER} />);

    // Default Brief view
    expect(screen.getByTestId("display-panel-brief")).toHaveTextContent("Three purchase orders are late");

    // Table view with filter & sorting
    await userEvent.click(screen.getByTestId("display-tab-table"));
    expect(screen.getByTestId("display-panel-table")).toHaveTextContent("Maple Labs");

    const filterInput = screen.getByTestId("display-table-filter");
    await userEvent.type(filterInput, "Cedar");
    expect(screen.getByTestId("display-panel-table")).toHaveTextContent("1 of 3 rows");
    await userEvent.clear(filterInput);

    // Numeric descending sort on open_amount column (index 3)
    await userEvent.click(screen.getByTestId("sort-col-3"));
    await userEvent.click(screen.getByTestId("sort-col-3"));
    const rows = screen.getAllByRole("row").slice(1);
    expect(rows[0]).toHaveTextContent("PO-1099");

    // Chart view auto-derived from numeric table column
    await userEvent.click(screen.getByTestId("display-tab-chart"));
    expect(screen.getByTestId("display-panel-chart")).toHaveTextContent("Late open purchase orders");

    // Cards view
    await userEvent.click(screen.getByTestId("display-tab-cards"));
    expect(screen.getByTestId("display-card-0")).toHaveTextContent("PO-1099");

    // Timeline view extracts dates & reverses order on click
    await userEvent.click(screen.getByTestId("display-tab-timeline"));
    expect(screen.getByTestId("display-panel-timeline")).toHaveTextContent("dated events");
    await userEvent.click(screen.getByTestId("timeline-order-toggle"));
    expect(screen.getByTestId("timeline-order-toggle")).toHaveTextContent("Newest first");

    // Evidence view shows SQL query and source label
    await userEvent.click(screen.getByTestId("display-tab-evidence"));
    expect(screen.getByTestId("display-panel-evidence")).toHaveTextContent("SELECT po_number");
    expect(screen.getByTestId("display-panel-evidence")).toHaveTextContent("Supplier delay thread");
  });

  it("copies formula-safe CSV cleanly without duplicating the footer Copy Markdown button", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    render(<AskDisplaySwitcher answer={SAMPLE_ANSWER} defaultView="table" />);
    expect(screen.queryByTestId("copy-markdown-btn")).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId("copy-csv-btn"));
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining("po_number,supplier"));
  });

  it("offers a metric selector instead of mixing incompatible Y-axis scales and includes key metrics in Cards", async () => {
    const wideAnswer = {
      ...SAMPLE_ANSWER,
      cited: [
        {
          about: "Late orders",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT po_number, supplier, status, order_date, expected_date, days_late, total_usd FROM bc.po",
          records: 2,
          columns: ["po_number", "supplier", "status", "order_date", "expected_date", "days_late", "total_usd"],
          rows: [
            ["PO-1042", "Maple Labs", "Open", "2026-10-01", "2026-11-18", "12", "42000"],
            ["PO-1010", "Cedar Packaging", "Open", "2026-10-02", "2026-11-12", "18", "18500"],
          ],
        },
      ],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={wideAnswer} defaultView="chart" />);
    expect(screen.getByTestId("chart-metric-selector")).toBeInTheDocument();
    expect(screen.getByTestId("chart-metric-5")).toHaveAttribute("aria-pressed", "true");
    await userEvent.click(screen.getByTestId("chart-metric-6"));
    expect(screen.getByTestId("chart-metric-6")).toHaveAttribute("aria-pressed", "true");

    await userEvent.click(screen.getByTestId("display-tab-cards"));
    const card0 = screen.getByTestId("display-card-0");
    expect(card0).toHaveTextContent("Days late");
    expect(card0).toHaveTextContent("12");
    expect(card0).toHaveTextContent("42,000.00");

    await userEvent.click(screen.getByTestId("display-tab-evidence"));
    const pre = screen.getByTestId("display-panel-evidence").querySelector("pre");
    expect(pre?.className).toContain("whitespace-pre-wrap");
    expect(pre?.className).toContain("break-words");
  });

  it("formats monthly bucket dates in Timeline consistently as Jan 2026 / Feb 2026", async () => {
    const monthlyAnswer = {
      ...SAMPLE_ANSWER,
      facts: [],
      cited: [
        {
          about: "Monthly revenue",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT month, revenue_cad FROM rev",
          records: 2,
          columns: ["month", "revenue_cad"],
          rows: [
            ["2026-01-01", "522285.5"],
            ["2026-02-01", "586696.5"],
          ],
        },
      ],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={monthlyAnswer} defaultView="timeline" />);
    const panel = screen.getByTestId("display-panel-timeline");
    expect(panel).toHaveTextContent("Jan 2026");
    expect(panel).toHaveTextContent("Feb 2026");
    expect(panel).not.toHaveTextContent("1 Jan 2026");
    expect(panel).toHaveTextContent("522,285.50");
  });
});

describe("Chart and Table tabs show what the answer is about (walk 12-01)", () => {
  const drops = {
    title: "Biggest drops",
    columns: ["rk", "currency", "customer_code", "customer", "oct", "nov", "drop"],
    rows: [
      [1, "CAD", "NIUB01", "Three Ships", 400, 100, -300],
      [2, "CAD", "ALPH02", "Alpha Co", 300, 100, -200],
      [1, "USD", "DIVE01", "Diversified", 500, 100, -400],
      [2, "USD", "SOAP01", "Soapbox", 200, 100, -100],
    ] as (string | number | null)[][],
  };
  it("plots a figure, never the rank, and names bars by customer, not currency or code", () => {
    const c = deriveChart(drops, "bar");
    expect(c?.series[0].name).not.toMatch(/^rk$/i);
    expect(c?.series[0].values).toEqual([400, 300, 500, 200]);
    expect(c?.labels).toEqual(["Three Ships", "Alpha Co", "Diversified", "Soapbox"]);
  });
  it("tabulates the table the answer wrote before rows of a lookup it cited", () => {
    const answer = {
      direct_answer: "Four open POs.\n\n| PO | Status |\n|---|---|\n| PO100109 | Open |\n| PO100585 | Open |",
      cited: [{ columns: ["kind", "status", "kind_total"], rows: [["PurchaseOrder", "open", "109"]], about: "names", query: "", as_of: null }],
    } as unknown as Answer;
    const t = extractTable(answer, undefined, undefined, undefined);
    expect(t?.columns).toEqual(["PO", "Status"]);
    expect(t?.rows).toHaveLength(2);
  });
});
