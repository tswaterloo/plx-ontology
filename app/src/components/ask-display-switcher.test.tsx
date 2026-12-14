import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import type { Answer } from "@/lib/types";
import {
  AskDisplaySwitcher,
  deriveChart,
  disambiguateTableLabels,
  extractTable,
  formatChartTitle,
  pickDefaultChartKind,
  pickLabelColumnIndex,
  readingsChart,
} from "./ask-display-switcher";
import { formatCellValue, isExplicitMetricColumn, isIdColumn, isNonMetricColumn } from "./answer-format";
import { sameDecimals } from "./charts/chart-view";
import { human } from "./charts/scale";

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
  it("a display-only saved row has no card or timeline action", async () => {
    const answer: Answer = {
      ...SAMPLE_ANSWER, direct_answer: "Order OR9842", cited: [], subjects: [], facts: [],
      evidence: [{ handle: "sql://" + "ab".repeat(10) + "#saved=1.50." + "b".repeat(64),
        system: "Query", kind: "Saved query row", title: "Saved query row · OR9842",
        when: "2026-11-28", opened: false, open_url: "/source?handle=saved",
        can_open: false, no_link: "Only the original reader can open this saved row." }],
    };
    render(<AskDisplaySwitcher answer={answer} defaultView="cards" />);
    const card = screen.getByTestId("display-card-0");
    expect(card).toHaveTextContent("OR9842");
    expect(card).toHaveTextContent("Only the original reader");
    expect(within(card).queryByRole("button")).toBeNull();
    expect(within(card).queryByRole("link")).toBeNull();
    await userEvent.click(screen.getByTestId("display-tab-timeline"));
    expect(screen.getByTestId("timeline-item-evidence-0")).toHaveTextContent("OR9842");
    expect(screen.queryByTestId("timeline-open-evidence-0")).toBeNull();
  });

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

    // one row per purchase order is a list, not a chart (12-05 owner): no Chart tab made from it
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();

    // Cards view
    await userEvent.click(screen.getByTestId("display-tab-cards"));
    expect(screen.getByTestId("display-card-0")).toHaveTextContent("PO-1099");

    // Timeline view extracts dates & reverses order on click
    await userEvent.click(screen.getByTestId("display-tab-timeline"));
    expect(screen.getByTestId("display-panel-timeline")).toHaveTextContent("dated events");
    await userEvent.click(screen.getByTestId("timeline-order-toggle"));
    expect(screen.getByTestId("timeline-order-toggle")).toHaveTextContent("Newest first");

    // Evidence view shows the source label, never the statement (owner 12-09)
    await userEvent.click(screen.getByTestId("display-tab-evidence"));
    expect(screen.getByTestId("display-panel-evidence")).not.toHaveTextContent(/SELECT|SQL/);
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

  it("makes no chart of its own from a wide table (owner 12-09: charts are the model's) and includes key metrics in Cards", async () => {
    const wideAnswer = {
      ...SAMPLE_ANSWER,
      cited: [
        {
          about: "Late orders by supplier",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT supplier, status, first_ordered, last_expected, days_late, total_usd FROM bc.po GROUP BY 1, 2",
          records: 2,
          columns: ["supplier", "status", "first_ordered", "last_expected", "days_late", "total_usd"],
          rows: [
            ["Maple Labs", "Open", "2026-10-01", "2026-11-18", "12", "42000"],
            ["Cedar Packaging", "Open", "2026-10-02", "2026-11-12", "18", "18500"],
          ],
        },
      ],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={wideAnswer} defaultView="chart" />);
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();
    expect(screen.queryByTestId("display-panel-chart")).toBeNull();

    await userEvent.click(screen.getByTestId("display-tab-cards"));
    const card0 = screen.getByTestId("display-card-0");
    expect(card0).toHaveTextContent("Days late");
    expect(card0).toHaveTextContent("12");
    expect(card0).toHaveTextContent("42,000.00");

    await userEvent.click(screen.getByTestId("display-tab-evidence"));
    expect(screen.getByTestId("display-panel-evidence").querySelector("pre")).toBeNull();
    expect(screen.getByTestId("display-panel-evidence")).not.toHaveTextContent(/SELECT|Inspect SQL/);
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

  it("hides the Chart tab for internal lookup metadata tables, merges case-only label duplicates, and keeps strictly one tab active", async () => {
    const lookupOnlyAnswer = {
      ...SAMPLE_ANSWER,
      direct_answer: "Found matching records across systems.",
      cited: [
        {
          about: "names",
          columns: ["kind", "status", "kind_total"],
          rows: [
            ["PurchaseOrder", "closed", "4"],
            ["PurchaseOrder", "ACTIVE", "2"],
            ["PurchaseOrder", "Active", "2"],
          ],
          records: 3,
          query: "",
          as_of: null,
        },
      ],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={lookupOnlyAnswer} />);
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();
    const tabs = screen.getAllByRole("tab");
    expect(tabs.filter((t) => t.getAttribute("aria-selected") === "true")).toHaveLength(1);

    await userEvent.click(screen.getByTestId("display-tab-evidence"));
    const tabsAfter = screen.getAllByRole("tab");
    expect(tabsAfter.filter((t) => t.getAttribute("aria-selected") === "true")).toHaveLength(1);
    expect(screen.getByTestId("display-tab-evidence")).toHaveAttribute("aria-selected", "true");

    // Case-only duplicate labels merge cleanly in deriveChart
    const cased = {
      title: "Orders by status",
      columns: ["status", "orders"],
      rows: [
        ["Closed", 4],
        ["ACTIVE", 2],
        ["Active", 2],
      ] as (string | number | null)[][],
    };
    const chart = deriveChart(cased, "bar");
    expect(chart?.labels).toEqual(["Closed", "Active"]);
    expect(chart?.series[0].values).toEqual([4, 4]);
  });

  it("strips bold/code markdown in chart numbers and labels and filters mixed % / Change / Invoices summary rows", async () => {
    const salesAnswer = {
      ...SAMPLE_ANSWER,
      direct_answer: [
        "Sales in November 2026 reached 821,661.03 CAD and 490,964.95 USD.",
        "",
        "| Period | CAD | USD |",
        "| --- | --- | --- |",
        "| **Nov 2026** | **821,661.03** | **490,964.95** |",
        "| __Oct 2026__ | __637,051.47__ | 380,123.45 |",
        "| Nov 2025 | `723,303.67` | 412,000.00 |",
        "| Change from Oct 2026 | +29.0% | +29.2% |",
        "| Change from Nov 2025 | +13.6% | +19.2% |",
        "| Invoices, Nov 2026 | 278 | 164 |",
      ].join("\n"),
      cited: [],
    } as unknown as Answer;

    const extracted = extractTable(salesAnswer, "What were our sales last month?", undefined, undefined);
    const cadChart = deriveChart(extracted, "bar", 1);
    expect(cadChart?.labels).toEqual(["Nov 2026", "Oct 2026", "Nov 2025"]);
    expect(cadChart?.series[0].name).toBe("CAD");
    expect(cadChart?.series[0].values).toEqual([821661.03, 637051.47, 723303.67]);

    const usdChart = deriveChart(extracted, "bar", 2);
    expect(usdChart?.labels).toEqual(["Nov 2026", "Oct 2026", "Nov 2025"]);
    expect(usdChart?.series[0].name).toBe("USD");
    expect(usdChart?.series[0].values).toEqual([490964.95, 380123.45, 412000]);

    // Homogeneous all-percent tables remain chartable without filtering out rows
    const pctOnly = {
      title: "Gross margin by customer",
      columns: ["Customer", "Margin"],
      rows: [
        ["**Maple Labs**", "**24.5%**"],
        ["Cedar Packaging", "18.2%"],
        ["North Co", "31.0%"],
      ] as (string | number | null)[][],
    };
    const pctChart = deriveChart(pctOnly, "bar");
    expect(pctChart?.labels).toEqual(["Maple Labs", "Cedar Packaging", "North Co"]);
    expect(pctChart?.series[0].values).toEqual([24.5, 18.2, 31]);

    // the answer drew no chart: no Chart tab is made from its table (owner 12-09)
    render(<AskDisplaySwitcher answer={salesAnswer} title="Sales last month" defaultView="chart" />);
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();

    // Cards and Table tabs strip markdown emphasis (** / __ / `) so literal asterisks never appear
    await userEvent.click(screen.getByTestId("display-tab-cards"));
    const card0 = screen.getByTestId("display-card-0");
    expect(card0).toHaveTextContent("Nov 2026");
    expect(card0).toHaveTextContent("821,661.03");
    expect(card0).toHaveTextContent("490,964.95");
    expect(card0).not.toHaveTextContent("**");
    const card1 = screen.getByTestId("display-card-1");
    expect(card1).toHaveTextContent("Oct 2026");
    expect(card1).not.toHaveTextContent("__");

    await userEvent.click(screen.getByTestId("display-tab-table"));
    const tablePanel = screen.getByTestId("display-panel-table");
    expect(tablePanel).not.toHaveTextContent("**Nov 2026**");
    expect(tablePanel).not.toHaveTextContent("**821,661.03**");
  });

  it("hides the Timeline tab when zero dated milestones exist and shows it with count when milestones exist", () => {
    const undatedAnswer = {
      ...SAMPLE_ANSWER,
      facts: [],
      cited: [
        {
          about: "Revenue by region",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT region, revenue_cad FROM rev",
          records: 2,
          columns: ["region", "revenue_cad"],
          rows: [
            ["East", "520000"],
            ["West", "410000"],
          ],
        },
      ],
    } as unknown as Answer;

    const { rerender } = render(<AskDisplaySwitcher answer={undatedAnswer} />);
    expect(screen.queryByTestId("display-tab-timeline")).not.toBeInTheDocument();

    rerender(<AskDisplaySwitcher answer={SAMPLE_ANSWER} />);
    const timelineTab = screen.getByTestId("display-tab-timeline");
    expect(timelineTab).toBeInTheDocument();
    expect(timelineTab).toHaveTextContent(/Timeline\s*4/);
  });

  it("Cards tab supports Show all >24 cards, RecordCell on secondary ID columns, field expand, inline filter, evidence fallback, and hides when empty", async () => {
    const manyRows = Array.from({ length: 28 }, (_, i) => [
      `Supplier ${i + 1}`,
      `PO${100100 + i}`,
      `SO${200100 + i}`,
      "Open",
      "2026-11-10",
      "2026-11-20",
      String(i + 2),
      String(1000 + i * 50),
      `Notes for row ${i + 1}`,
    ]);
    const bigAnswer = {
      ...SAMPLE_ANSWER,
      facts: [],
      subjects: [],
      cited: [
        {
          about: "Wide open POs",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT * FROM open_pos",
          records: 28,
          columns: [
            "supplier",
            "po_number",
            "so_number",
            "status",
            "order_date",
            "expected_date",
            "days_late",
            "open_amount",
            "warehouse_note",
          ],
          rows: manyRows,
        },
      ],
    } as unknown as Answer;

    const user = userEvent.setup();
    render(<AskDisplaySwitcher answer={bigAnswer} defaultView="cards" />);

    // Initially renders 24 cards with explicit "Show all 28 cards" button (never silently truncated!)
    expect(screen.getAllByTestId(/^display-card-\d+$/)).toHaveLength(24);
    const showAllBtn = screen.getByTestId("cards-show-all");
    expect(showAllBtn).toHaveTextContent("Show all 28 cards");

    // RecordCell renders on non-col-0 ID columns (po_number & so_number)
    const card0 = screen.getByTestId("display-card-0");
    expect(card0.querySelector('button[title="Open PO number PO100100"]')).not.toBeNull();
    expect(card0.querySelector('button[title="Open SO number SO200100"]')).not.toBeNull();

    // Expanding hidden fields (>6 cols) reveals warehouse_note
    expect(card0).not.toHaveTextContent("Notes for row 1");
    await user.click(screen.getByTestId("card-expand-0"));
    expect(card0).toHaveTextContent("Notes for row 1");

    // Clicking Show all reveals all 28 cards
    await user.click(showAllBtn);
    expect(screen.getAllByTestId(/^display-card-\d+$/)).toHaveLength(28);

    // Inline filter bar inside Cards works and clears cleanly
    const filter = screen.getByTestId("display-cards-filter");
    await user.type(filter, "PO100127");
    expect(screen.getAllByTestId(/^display-card-\d+$/)).toHaveLength(1);
    await user.click(screen.getByTestId("cards-clear-filter-icon"));
    expect(screen.getAllByTestId(/^display-card-\d+$/)).toHaveLength(24);

    // Non-table answer with evidence populates Cards from evidence (never dead empty state)
    const evidenceOnlyAnswer = {
      ...SAMPLE_ANSWER,
      direct_answer: "Reviewed two emails from Croda.",
      cited: [],
      facts: [],
      subjects: [],
      evidence: [
        {
          handle: "graph-mail://m/1@1",
          system: "Email",
          kind: "Email",
          title: "RE: PO100432 delivery update",
          who: "Sarah Kim",
          when: "2026-11-22T15:00:00Z",
          excerpt: "Confirmed shipment arrives Friday.",
          open_url: "/source?handle=graph-mail%3A%2F%2Fm%2F1%401",
          external_url: "https://outlook.office365.com/owa/?ItemID=1",
          external_label: "Open in Outlook",
        },
      ],
    } as unknown as Answer;
    render(<AskDisplaySwitcher answer={evidenceOnlyAnswer} defaultView="cards" />);
    expect(screen.getByText("RE: PO100432 delivery update")).toBeInTheDocument();

    // Truly empty cards hides the Cards tab completely
    const proseOnly = {
      ...SAMPLE_ANSWER,
      direct_answer: "No structured cards here.",
      cited: [],
      facts: [{ text: "One undated fact", sources: [] }],
      subjects: [],
      evidence: [],
    } as unknown as Answer;
    const { container } = render(<AskDisplaySwitcher answer={proseOnly} />);
    expect(container.querySelector('[data-testid="display-tab-cards"]')).toBeNull();
  });

  it("Chart tab switches server line chart to Bar cleanly, supports multiple charts, and Evidence Query #2 Inspect rows selects Query #2", async () => {
    const multiAnswer = {
      ...SAMPLE_ANSWER,
      direct_answer: "Summary of two queries.",
      charts: [
        {
          kind: "line",
          title: "Monthly Revenue Trend",
          x: "month",
          labels: ["Jan", "Feb", "Mar"],
          series: [{ name: "Revenue", values: [100, 140, 180] }],
        },
        {
          kind: "pie",
          title: "Share by Region",
          x: "region",
          labels: ["East", "West"],
          series: [{ name: "Share", values: [60, 40] }],
        },
      ],
      cited: [
        {
          about: "First query POs",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT po_number, total FROM first_q",
          records: 1,
          columns: ["po_number", "total"],
          rows: [["PO-1111", "1000"]],
        },
        {
          about: "Second query invoices",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT invoice_number, balance FROM second_q",
          records: 1,
          columns: ["invoice_number", "balance"],
          rows: [["IN000999", "2500"]],
        },
      ],
    } as unknown as Answer;

    const user = userEvent.setup();
    render(<AskDisplaySwitcher answer={multiAnswer} defaultView="chart" />);

    // Server chart is "line" -> single compact top-right trigger reads "Line" (zero noisy inline BI pill row)
    expect(screen.getByTestId("chart-type-trigger")).toHaveTextContent("Line");
    expect(screen.queryByTestId("chart-kind-bar")).toBeNull();

    // Opening the compact chart-type popover and switching to Bar activates Bar cleanly
    await user.click(screen.getByTestId("chart-type-trigger"));
    expect(screen.getByTestId("chart-kind-line")).toHaveAttribute("aria-checked", "true");
    await user.click(screen.getByTestId("chart-kind-bar"));
    expect(screen.getByTestId("chart-type-trigger")).toHaveTextContent("Bar");

    // Multi-chart switcher switches to chart #2 ("Share by Region")
    expect(screen.getByTestId("chart-picker")).toBeInTheDocument();
    await user.click(screen.getByTestId("chart-pick-1"));
    expect(screen.getByTestId("display-panel-chart")).toHaveTextContent("Share by Region");
    expect(screen.getByTestId("chart-type-trigger")).toHaveTextContent("Pie");

    // Evidence tab Query #2 "Inspect rows" selects Table #2 ("IN000999") before switching to Table
    await user.click(screen.getByTestId("display-tab-evidence"));
    await user.click(screen.getByTestId("inspect-query-rows-1"));
    const tablePanel = screen.getByTestId("display-panel-table");
    expect(tablePanel).toHaveTextContent("IN000999");
    expect(tablePanel).not.toHaveTextContent("PO-1111");
  });

  it("Timeline includes dated evidence and work_items with clickable links", async () => {
    const timelineAnswer = {
      ...SAMPLE_ANSWER,
      cited: [],
      facts: [],
      evidence: [
        {
          handle: "graph-mail://m/99@1",
          system: "Email",
          kind: "Email",
          title: "Carrier customs delay notice",
          who: "Logistics",
          when: "2026-11-15T09:00:00Z",
          excerpt: "Held at border.",
          open_url: "/source?handle=graph-mail%3A%2F%2Fm%2F99%401",
          external_url: "https://outlook.office365.com/owa/?ItemID=99",
          external_label: "Open in Outlook",
        },
      ],
      work_items: [
        {
          title: "Follow-ups",
          items: [
            {
              source: "Teams",
              who: "Ana",
              when: "2026-11-19",
              text: "Confirm revised ETA with customer",
              open_url: "/object/SalesOrder/SO-5555",
            },
          ],
        },
      ],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={timelineAnswer} defaultView="timeline" />);
    const panel = screen.getByTestId("display-panel-timeline");
    expect(panel).toHaveTextContent("Carrier customs delay notice");
    expect(panel).toHaveTextContent("Confirm revised ETA with customer");
    expect(screen.getByTestId("timeline-open-evidence-0")).toHaveAttribute(
      "href",
      "https://outlook.office365.com/owa/?ItemID=99",
    );
    expect(screen.getByTestId("timeline-open-work-0-0")).toBeInTheDocument();
  });

  it("Timeline ignores status/detail substring traps and picks the actual date column (P0 regression)", () => {
    const statusTableAnswer = {
      ...SAMPLE_ANSWER,
      facts: [],
      evidence: [],
      cited: [
        {
          about: "Orders with status and detail",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT po_number, supplier, status, detail, order_date FROM orders",
          records: 2,
          columns: ["po_number", "supplier", "status", "detail", "order_date"],
          rows: [
            ["PO-1042", "Maple Labs", "Open", "Awaiting truck", "2026-11-18"],
            ["PO-1099", "Cedar Packaging", "Late", "Resin delay", "2026-11-25"],
          ],
        },
      ],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={statusTableAnswer} defaultView="timeline" />);
    const panel = screen.getByTestId("display-panel-timeline");
    expect(panel).toHaveTextContent("2 dated events");
    expect(panel).toHaveTextContent("PO-1042");
    expect(panel).toHaveTextContent("PO-1099");
    expect(panel).toHaveTextContent("18 Nov 2026");
    expect(panel).toHaveTextContent("25 Nov 2026");
  });

  it("Cards Inspect opens PO-1099 (not PO-1042) even when row contains short numeric cell '1' (P0 regression)", async () => {
    const received: Array<{ q?: string; kind?: string }> = [];
    const listener = (e: Event) => {
      received.push((e as CustomEvent).detail);
    };
    window.addEventListener("workbench:open-record", listener);

    const cardTargetAnswer = {
      ...SAMPLE_ANSWER,
      facts: [],
      subjects: [
        {
          object_id: "PurchaseOrder:bc:PO-1042",
          type: "PurchaseOrder",
          label: "PO-1042",
          open_url: "/object/PurchaseOrder/PO-1042",
        },
      ],
      cited: [
        {
          about: "Late POs",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT po_number, supplier, line_count FROM pos",
          records: 1,
          columns: ["po_number", "supplier", "line_count"],
          rows: [["PO-1099", "Maple Labs", "1"]],
        },
      ],
    } as unknown as Answer;

    const user = userEvent.setup();
    render(<AskDisplaySwitcher answer={cardTargetAnswer} defaultView="cards" />);
    await user.click(screen.getByTestId("card-inspect-0"));
    window.removeEventListener("workbench:open-record", listener);

    expect(received).toEqual([{ q: "PO-1099", kind: "PO number" }]);
  });

  it("resets tableFilter and activeTableIdx when answer prop changes and links ERP evidence in Timeline", async () => {
    const first = {
      ...SAMPLE_ANSWER,
      answer_id: "ans-reset-1",
      facts: [],
      evidence: [
        {
          handle: "sage://AROBL/CUST01|IN00000366",
          system: "Sage",
          kind: "Open document",
          title: "Open document",
          who: "CUST01",
          when: "2026-11-10",
          excerpt: null,
          open_url: null,
          external_url: null,
          external_label: null,
        },
      ],
    } as unknown as Answer;
    const second = {
      ...SAMPLE_ANSWER,
      answer_id: "ans-reset-2",
      facts: [],
      evidence: [],
      cited: [
        {
          about: "Fresh table",
          as_of: "2026-11-28T10:00:00Z",
          query: "SELECT po_number FROM pos",
          records: 1,
          columns: ["po_number"],
          rows: [["PO-9999"]],
        },
      ],
    } as unknown as Answer;

    const user = userEvent.setup();
    const { rerender } = render(<AskDisplaySwitcher answer={first} defaultView="timeline" />);
    expect(screen.getByTestId("timeline-open-evidence-0")).toHaveAttribute("href", "/source?handle=sage%3A%2F%2FAROBL%2FCUST01%7CIN00000366");

    await user.click(screen.getByTestId("display-tab-table"));
    await user.type(screen.getByTestId("display-table-filter"), "Cedar");
    expect(screen.getByTestId("display-table-filter")).toHaveValue("Cedar");

    rerender(<AskDisplaySwitcher answer={second} defaultView="table" />);
    expect(screen.getByTestId("display-table-filter")).toHaveValue("");
    expect(screen.getByTestId("display-panel-table")).toHaveTextContent("PO-9999");
  });

  it("excludes ID/invoice/code columns from chart metrics and thousands-comma formatting, cleans verbose chart titles, and disambiguates duplicate table pills", async () => {
    // Identifier detection rules: word-bounded ID tokens excluded unless explicit metric/amount named
    expect(isNonMetricColumn("Vendor invoice")).toBe(true);
    expect(isIdColumn("Vendor invoice")).toBe(true);
    expect(isNonMetricColumn("Document no.")).toBe(true);
    expect(isNonMetricColumn("Carrier BOL")).toBe(true);
    expect(isNonMetricColumn("Tracking")).toBe(true);
    expect(isNonMetricColumn("Phone")).toBe(true);
    expect(isNonMetricColumn("Zip")).toBe(true);
    expect(isNonMetricColumn("Postal")).toBe(true);
    expect(isNonMetricColumn("Year")).toBe(true);
    expect(isNonMetricColumn("Account")).toBe(true);
    // Explicit metrics override identifier tokens
    expect(isNonMetricColumn("Invoice total")).toBe(false);
    expect(isNonMetricColumn("PO amount")).toBe(false);
    expect(isNonMetricColumn("Account balance")).toBe(false);
    expect(isNonMetricColumn("Invoice count")).toBe(false);
    expect(isNonMetricColumn("USD")).toBe(false);
    expect(isNonMetricColumn("Days late")).toBe(false);

    // Entity-noun + date/descriptor tokens are NOT flagged as non-metric IDs, while explicit code/id tokens still are
    expect(isNonMetricColumn("Invoice date")).toBe(false);
    expect(isNonMetricColumn("Invoice month")).toBe(false);
    expect(isNonMetricColumn("Account name")).toBe(false);
    expect(isNonMetricColumn("SKU description")).toBe(false);
    expect(isNonMetricColumn("Status code")).toBe(true);
    expect(isNonMetricColumn("Invoice number")).toBe(true);

    // Acronym-CamelCase splitting & currency-symbol / expanded metric tokens
    expect(isNonMetricColumn("PONumber")).toBe(true);
    expect(isIdColumn("PONumber")).toBe(true);
    expect(isExplicitMetricColumn("POAmount")).toBe(true);
    expect(isNonMetricColumn("POAmount")).toBe(false);
    expect(isExplicitMetricColumn("USDTotal")).toBe(true);
    expect(isNonMetricColumn("USDTotal")).toBe(false);
    expect(isExplicitMetricColumn("Invoice ($)")).toBe(true);
    expect(isExplicitMetricColumn("Fee €")).toBe(true);
    expect(isExplicitMetricColumn("Cost £")).toBe(true);
    for (const metricCol of ["Subtotal", "Net", "Gross", "Owed", "Paid", "Tax", "Units", "Lines", "Items", "Change"]) {
      expect(isExplicitMetricColumn(metricCol)).toBe(true);
      expect(isNonMetricColumn(metricCol)).toBe(false);
    }
    // Sales order / Sales invoice / Credit note stay non-metric (not misclassified as metrics)
    expect(isNonMetricColumn("Sales order")).toBe(true);
    expect(isNonMetricColumn("Sales invoice")).toBe(true);
    expect(isExplicitMetricColumn("Credit note")).toBe(false);

    // No thousands commas on numeric identifier columns
    expect(formatCellValue("5099056", "Vendor invoice")).toBe("5099056");
    expect(formatCellValue("15399215", "Vendor invoice")).toBe("15399215");
    expect(formatCellValue("40100", "Account")).toBe("40100");
    expect(formatCellValue("5551234", "Phone")).toBe("5551234");
    expect(formatCellValue("2775", "USD")).toBe("2,775.00");

    const longPrompt =
      "Pull all supplier invoices and carrier freight bills for 2025 and 2026, reconcile every payment against open balances, verify zero discrepancies, and summarize the ledger in a clean workbook for finance review";

    const vendorInvoiceAnswer = {
      ...SAMPLE_ANSWER,
      answer_id: "ans-vendor-inv",
      direct_answer: "Two invoices were settled in full.",
      facts: [],
      subjects: [],
      cited: [
        {
          about: "supplier invoices",
          as_of: "2026-12-03T10:00:00Z",
          query: "SELECT vendor_invoice, inv_date, usd, account FROM ap_ledger",
          records: 2,
          columns: ["Vendor invoice", "Date", "USD", "Account"],
          rows: [
            ["5099056", "2025-07-16", "2775.00", "40100"],
            ["15399215", "2025-10-06", "2902.65", "40100"],
          ],
        },
        {
          about: "supplier invoices",
          as_of: "2026-12-03T10:00:00Z",
          query: "SELECT vendor_invoice, inv_date, usd, account FROM ap_ledger_2",
          records: 2,
          columns: ["Vendor invoice", "Date", "USD", "Account"],
          rows: [
            ["5099099", "2025-11-01", "1100.00", "40100"],
            ["15399288", "2025-12-01", "1400.00", "40100"],
          ],
        },
      ],
    } as unknown as Answer;

    // Derived chart picks USD (NOT Vendor invoice 5099056/15399215 or Account 40100) and derives a clean short title (never the raw user prompt)
    const extracted = extractTable(vendorInvoiceAnswer, longPrompt, undefined, undefined);
    const derived = deriveChart(extracted, "bar");
    expect(derived?.series[0].name).toBe("USD");
    expect(derived?.series[0].values).toEqual([2775, 2902.65]);
    expect(derived?.title.length).toBeLessThanOrEqual(72);
    expect(derived?.title).toBe("Supplier invoices");
    expect(formatChartTitle(longPrompt, "USD", "Date")).toBe("USD by Date");

    // Verbose title without series/label caps cleanly at word boundary with ellipsis
    const capped = formatChartTitle(longPrompt);
    expect(capped.length).toBeLessThanOrEqual(72);
    expect(capped.endsWith("\u2026")).toBe(true);

    // Duplicate table picker labels disambiguate via a distinct column, else a condition only
    // that read has, else keep the business name (never "· #1" / "· #2": 12-05 owner)
    expect(
      disambiguateTableLabels([
        { title: "supplier invoices", columns: ["Vendor invoice", "USD"], rows: [] },
        { title: "supplier invoices", columns: ["Vendor invoice", "USD"], rows: [] },
      ]),
    ).toEqual(["supplier invoices", "supplier invoices"]);
    expect(
      disambiguateTableLabels([
        { title: "Supplier invoices", columns: ["Vendor invoice", "USD"], rows: [], said: ["supplier contains \u201crobertet\u201d"] },
        { title: "Supplier invoices", columns: ["Vendor invoice", "USD"], rows: [], said: ["document date on or after 1 Jan 2025", "supplier contains \u201cstork\u201d"] },
      ]),
    ).toEqual(["Supplier invoices \u00b7 supplier contains \u201crobertet\u201d", "Supplier invoices \u00b7 document date on or after 1\u2026"]);
    expect(
      disambiguateTableLabels([
        { title: "supplier invoices", columns: ["Vendor invoice", "USD"], rows: [] },
        { title: "supplier invoices", columns: ["Vendor invoice", "CAD"], rows: [] },
      ]),
    ).toEqual(["supplier invoices · USD", "supplier invoices · CAD"]);

    // Rendered Table, Cards, and Chart views keep raw IDs without commas and disambiguated table pills
    const user = userEvent.setup();
    render(<AskDisplaySwitcher answer={vendorInvoiceAnswer} title={longPrompt} defaultView="table" />);
    const tablePanel = screen.getByTestId("display-panel-table");
    expect(tablePanel).toHaveTextContent("5099056");
    expect(tablePanel).toHaveTextContent("15399215");
    expect(tablePanel).toHaveTextContent("40100");
    expect(tablePanel).not.toHaveTextContent("5,099,056");
    expect(tablePanel).not.toHaveTextContent("15,399,215");
    expect(tablePanel).not.toHaveTextContent("40,100");
    expect(tablePanel).toHaveTextContent("2,775.00");

    // Duplicate pills keep the business name, never an internal "#1"
    expect(screen.getByTestId("table-table-pick-0")).toHaveTextContent(/^Supplier invoices2$/);
    expect(screen.getByTestId("table-table-pick-1")).not.toHaveTextContent("#");

    // Cards view also preserves raw IDs without commas
    await user.click(screen.getByTestId("display-tab-cards"));
    const cardsPanel = screen.getByTestId("display-panel-cards");
    expect(cardsPanel).toHaveTextContent("5099056");
    expect(cardsPanel).toHaveTextContent("15399215");
    expect(cardsPanel).not.toHaveTextContent("5,099,056");
    expect(cardsPanel).not.toHaveTextContent("15,399,215");

    // one row per invoice is a list: no Chart tab is made from it (12-05 owner)
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();
  });

  it("uses the same label column in pickDefaultChartKind() and deriveChart() when col 0 is an ID/code or repeating column", () => {
    const timeSeriesWithLeadingCurrency = {
      title: "Monthly spend",
      columns: ["Currency", "Month", "Amount"],
      rows: [
        ["CAD", "2026-01-01", "1200"],
        ["CAD", "2026-02-01", "1500"],
        ["CAD", "2026-03-01", "1800"],
        ["CAD", "2026-04-01", "2100"],
      ],
    };
    expect(pickLabelColumnIndex(timeSeriesWithLeadingCurrency, [2])).toBe(1);
    expect(pickDefaultChartKind(timeSeriesWithLeadingCurrency, 2)).toBe("area");
    const derivedArea = deriveChart(timeSeriesWithLeadingCurrency, "auto", 2);
    expect(derivedArea?.kind).toBe("area");
    expect(derivedArea?.labels).toEqual(["1 Jan 2026", "1 Feb 2026", "1 Mar 2026", "1 Apr 2026"]);

    const longNamesWithLeadingCode = {
      title: "Spend by supplier",
      columns: ["Vendor Code", "Supplier Name", "Total USD"],
      rows: [
        ["V01", "North American Fragrance & Botanicals Ltd", "42000"],
        ["V02", "Pacific Natural Essential Oils Corp", "31000"],
        ["V03", "Atlantic Specialty Packaging Group Inc", "19500"],
      ],
    };
    expect(pickLabelColumnIndex(longNamesWithLeadingCode, [2])).toBe(1);
    expect(pickDefaultChartKind(longNamesWithLeadingCode, 2)).toBe("hbar");
    const derivedHbar = deriveChart(longNamesWithLeadingCode, "auto", 2);
    expect(derivedHbar?.kind).toBe("bar");
    expect(derivedHbar?.spec?.horizontal).toBe(true);
    expect(derivedHbar?.labels[0]).toBe("North American Fragrance & Botanicals Ltd");
  });

  it("collapses >3 sub-tables into More tables dropdown, avoids generic Answer table chart heading, deduplicates timeline mailbox copies, and keeps Evidence tab on follow-up turns", async () => {
    const user = userEvent.setup();
    expect(formatChartTitle("Answer table", "Amount", "Supplier")).toBe("Amount by Supplier");

    const manyTablesAnswer = {
      answer_id: "a-many",
      question: "Review vendor documents",
      direct_answer: "Summary.\n\n| Supplier | Amount |\n|---|---|\n| North Co | 100 |\n| South Ltd | 200 |",
      cited: [1, 2, 3, 4].map((k) => ({
        about: `Sub table ${k}`,
        columns: ["Code", "Total"],
        rows: [[`C${k}`, `${k * 10}`]],
        records: 1,
        query: `SELECT code, total FROM t${k}`,
      })),
      evidence: [
        {
          handle: "graph-mail://mbx-a/msg1@v1",
          system: "Email",
          kind: "Email",
          title: "Re: Freight quote",
          who: "Alice <alice@example.com>",
          when: "2026-10-01T14:00:10Z",
          excerpt: "On Wed, Oct 1 wrote:\nFrom: Bob\nSent: Tue\nQuote is attached.",
          opened: true,
          open_url: null,
          external_url: null,
          external_label: null,
        },
        {
          handle: "graph-mail://mbx-b/msg2@v1",
          system: "Email",
          kind: "Email",
          title: "Freight quote",
          who: "Alice <alice@example.com>",
          when: "2026-10-01T14:00:20Z",
          excerpt: "Quote is attached.",
          opened: false,
          open_url: null,
          external_url: null,
          external_label: null,
        },
        {
          handle: "bc://prod/po/1",
          system: "BC",
          kind: "Purchase order",
          title: "PO 100414",
          who: "North Co",
          when: "2026-10-02",
          excerpt: "po_number: PO100414 · ordered_quantity: 50",
          opened: false,
          open_url: null,
          external_url: null,
          external_label: null,
        },
      ],
    } as unknown as Answer;

    const { unmount } = render(<AskDisplaySwitcher answer={manyTablesAnswer} defaultView="table" />);
    // 5 total tables: 3 inline + More tables (2) dropdown
    expect(screen.getByTestId("table-table-pick-0")).toBeInTheDocument();
    expect(screen.getByTestId("table-table-pick-2")).toBeInTheDocument();
    expect(screen.queryByTestId("table-table-pick-3")).toBeNull();
    const moreBtn = screen.getByTestId("table-more-tables-btn");
    expect(moreBtn).toHaveTextContent("More tables (2)");
    await user.click(moreBtn);
    expect(screen.getByTestId("table-table-pick-3")).toBeInTheDocument();
    await user.click(screen.getByTestId("table-table-pick-3"));
    expect(screen.getByTestId("display-panel-table")).toHaveTextContent("C3");

    // Timeline deduplicates identical emails across mailbox copies and humanizes snake_case ERP snippets
    await user.click(screen.getByTestId("display-tab-timeline"));
    const tl = screen.getByTestId("display-panel-timeline");
    expect(screen.getAllByText(/Freight quote/i)).toHaveLength(1);
    expect(tl).toHaveTextContent("PO number: PO100414");
    expect(tl).toHaveTextContent("Ordered quantity: 50");
    expect(tl).not.toHaveTextContent("ordered_quantity:");
    unmount();

    // Follow-up turn with 0 direct sources keeps Evidence tab via turnSteps + priorEvidence
    const followUpAnswer = {
      answer_id: "a-fu",
      question: "Summarize that in CAD",
      direct_answer: "| Item | CAD |\n|---|---|\n| A | 100 |\n| B | 200 |",
      cited: [],
      evidence: [],
      facts: [],
      subjects: [],
    } as unknown as Answer;
    render(
      <AskDisplaySwitcher
        answer={followUpAnswer}
        turnSteps={["Checking the business records"]}
        priorEvidence={manyTablesAnswer.evidence}
      />,
    );
    const evTab = screen.getByTestId("display-tab-evidence");
    expect(evTab).toBeInTheDocument();
    await user.click(evTab);
    expect(screen.getByTestId("evidence-turn-steps")).toHaveTextContent("Checking the business records");
    expect(screen.getByTestId("evidence-prior-sources")).toHaveTextContent("Based on earlier sources in this conversation");
  });

  it("deduplicates cross-source Timeline entries sharing the same minute and normalized title while keeping the richest Outlook link", async () => {
    const user = userEvent.setup();
    const dupAnswer = {
      answer_id: "a-tl-dup",
      question: "Show recent emails about Sidia shipping costs",
      direct_answer: "Three copies of the same email appeared across mailboxes.",
      tables: [
        {
          title: "Emails",
          columns: ["subject", "sent_at", "from"],
          rows: [
            ["Sidia shipping costs", "2026-12-02T17:38:04Z", "ops@partner.example"],
            ["  Sidia  shipping costs ", "2026-12-02T17:38:19Z", "ops@partner.example"],
          ],
        },
      ],
      evidence: [
        {
          system: "Email",
          kind: "Email",
          handle: "email://mailbox-a/msg-123",
          title: "Sidia shipping costs",
          who: "Alex <ops@partner.example>",
          when: "2026-12-02T17:38:00Z",
          excerpt: "Confirming the revised shipping costs for Sidia.",
          open_url: null,
          external_url: "https://outlook.office365.com/mail/id/msg-123",
          external_label: "Open in Outlook",
        },
      ],
      cited: [],
      facts: [],
      subjects: [],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={dupAnswer} defaultView="timeline" />);
    const tl = screen.getByTestId("display-panel-timeline");
    expect(within(tl).getAllByText(/Sidia shipping costs/i)).toHaveLength(1);
    const link = within(tl).getByRole("link", { name: /Open/i });
    expect(link).toHaveAttribute("href", "https://outlook.office365.com/mail/id/msg-123");
    expect(tl).toHaveTextContent("Outlook");
    // Verify tab count reflects deduplicated entry count (1, not 3)
    expect(screen.getByTestId("display-tab-timeline")).toHaveTextContent(/Timeline\s*1/);
    await user.click(screen.getByTestId("display-tab-timeline"));
  });

  it("keeps distinct same-minute Timeline entries separate when handles or email senders differ", () => {
    const distinctAnswer = {
      answer_id: "a-tl-distinct",
      question: "Show same-day files and multi-sender replies",
      direct_answer: "Two separate files and two separate senders in the same minute.",
      tables: [
        {
          title: "Emails",
          columns: ["subject", "sent_at", "from"],
          rows: [["Sidia shipping costs", "2026-12-02T17:38:04Z", "alex@partner.example"]],
        },
      ],
      evidence: [
        // Matches SQL row above -> collapses into 1 entry for Alex
        {
          system: "Email",
          kind: "Email",
          handle: "email://mailbox-a/msg-alex",
          title: "Sidia shipping costs",
          who: "Alex <alex@partner.example>",
          when: "2026-12-02T17:38:00Z",
          excerpt: "Alex confirms the freight rate.",
          open_url: null,
          external_url: "https://outlook.office365.com/mail/id/msg-alex",
          external_label: "Open in Outlook",
        },
        // Different sender in the same minute with the same subject -> stays separate
        {
          system: "Email",
          kind: "Email",
          handle: "email://mailbox-b/msg-blair",
          title: "Sidia shipping costs",
          who: "Blair <blair@partner.example>",
          when: "2026-12-02T17:38:22Z",
          excerpt: "Blair adds customs broker fee details.",
          open_url: null,
          external_url: "https://outlook.office365.com/mail/id/msg-blair",
          external_label: "Open in Outlook",
        },
        // Two distinct files/ERP records on the same date with different handles -> stay separate
        {
          system: "SharePoint",
          kind: "File",
          handle: "sharepoint://site/doc-1",
          title: "COA summary",
          who: "QA",
          when: "2026-12-02",
          excerpt: "Batch 101 certificate.",
          open_url: "/source?handle=sharepoint%3A%2F%2Fsite%2Fdoc-1",
          external_url: null,
          external_label: null,
        },
        {
          system: "SharePoint",
          kind: "File",
          handle: "sharepoint://site/doc-2",
          title: "COA summary",
          who: "QA",
          when: "2026-12-02",
          excerpt: "Batch 102 certificate.",
          open_url: "/source?handle=sharepoint%3A%2F%2Fsite%2Fdoc-2",
          external_url: null,
          external_label: null,
        },
      ],
      cited: [],
      facts: [],
      subjects: [],
    } as unknown as Answer;

    render(<AskDisplaySwitcher answer={distinctAnswer} defaultView="timeline" />);
    const tl = screen.getByTestId("display-panel-timeline");
    expect(within(tl).getAllByText(/Sidia shipping costs/i)).toHaveLength(2);
    expect(within(tl).getAllByText(/COA summary/i)).toHaveLength(2);
    expect(screen.getByTestId("display-tab-timeline")).toHaveTextContent(/Timeline\s*4/);
  });
});

describe("answer chrome reads as product UI (12-05 owner walk)", () => {
  const pk = (code: string, doc: string) =>
    `api://sage.ap_open_document/${encodeURIComponent(JSON.stringify({ _sage_pk: `${code}      |${doc}   ` }))}@v1`;
  const robertet = {
    ...SAMPLE_ANSWER,
    facts: [],
    subjects: [],
    cited: [
      {
        about: "suppliers",
        as_of: "2026-12-05T04:00:00Z",
        query: "SELECT name, supplier_code FROM suppliers WHERE name ILIKE '%stork%'",
        records: 2,
        columns: ["name", "supplier_code"],
        rows: [["Stork Logistical Solutions", "BLAN01"], ["Robertet, Inc.(ACH)", "ROBE11"]],
        work: { views: ["suppliers"], filters: [], more_filters: 0, said: ["name contains “stork”"] },
      },
      {
        about: "department totals",
        as_of: "2026-12-05T04:00:00Z",
        query: "SELECT department, count(*) AS people FROM staff GROUP BY 1",
        records: 3,
        columns: ["department", "people"],
        rows: [["Customer Service", "21"], ["Production", "20"], ["Sales", "12"]],
      },
    ],
    evidence: [
      { handle: pk("BLAN01", "1752"), system: "Sage", kind: "Supplier invoice", title: "Supplier invoice 1752", who: null, when: "2025-07-18", excerpt: null, opened: true, open_url: null, external_url: null, external_label: null },
      { handle: pk("ROBE11", "5099056"), system: "Sage", kind: "Supplier invoice", title: "Supplier invoice 5099056 · Robertet, Inc.(ACH)", who: "Robertet, Inc.(ACH)", when: "2025-07-16", excerpt: null, opened: true, open_url: null, external_url: null, external_label: null },
    ],
  } as unknown as Answer;

  it("names the party on every timeline event, once, spaced as people write it", async () => {
    render(<AskDisplaySwitcher answer={robertet} defaultView="timeline" />);
    const tl = screen.getByTestId("display-panel-timeline");
    // the supplier the answer's own rows name for code BLAN01
    expect(tl).toHaveTextContent("Supplier invoice 1752 · Stork Logistical Solutions");
    expect(tl).toHaveTextContent("Supplier invoice 5099056 · Robertet, Inc. (ACH)");
    expect(within(tl).getAllByText(/Robertet, Inc\./)).toHaveLength(1);   // not again under the title
    expect(tl).not.toHaveTextContent("Inc.(ACH)");
  });

  it("a table's conditions are words; its groups are not charted unless the answer drew a chart", async () => {
    render(<AskDisplaySwitcher answer={robertet} defaultView="table" />);
    // the suppliers read: its business name and its condition in words, never "#1" or SQL
    expect(screen.getByTestId("table-table-pick-0")).toHaveTextContent(/^Suppliers2$/);
    expect(screen.getByTestId("table-conditions")).toHaveTextContent("Where name contains “stork”.");
    expect(screen.getByTestId("display-panel-table")).not.toHaveTextContent("ILIKE");
    await userEvent.click(screen.getByTestId("table-table-pick-1"));
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();
  });
  it("says each search once, a blank group by name, and the working as a clerk reads it (round 2)", async () => {
    const lookup = { about: "certificates of analysis, customers, suppliers", columns: ["kind", "n"], rows: [["supplier", "1"]], records: 5, as_of: "2026-12-05T01:00:00Z" };
    const answer = {
      ...robertet,
      evidence: [{ handle: "sql://x", system: "Query", kind: "Calculation", title: "Computed from staff", who: null, when: null, excerpt: null, opened: true, open_url: null, external_url: null, external_label: null }],
      cited: [
        { ...lookup },
        { ...lookup, rows: [["customer", "1"]], records: 12 },
        { about: "staff", as_of: "2026-12-05T01:00:00Z", query: "SELECT department, count(*) AS people FROM staff GROUP BY 1", records: 2,
          columns: ["department", "people"], rows: [[null, "51"], ["Finance", "4"]], work: { views: ["staff"], filters: [], more_filters: 0, said: [] } },
      ],
    } as unknown as Answer;
    render(<AskDisplaySwitcher answer={answer} defaultView="evidence" />);
    const titles = screen.getAllByTestId(/^data-read-title-/).map((t) => t.textContent);
    expect(titles).toEqual(["Searched across certificates of analysis, customers, suppliers", "Staff"]);
    expect(screen.getByTestId("display-panel-evidence")).toHaveTextContent("2 searches, 17 matches");
    await userEvent.click(screen.getByTestId("display-tab-table"));
    expect(screen.getByTestId("display-panel-table")).toHaveTextContent("No department");
  });
  it("reads the headline's metric as dated readings, and draws no chart the answer did not (items 60-61; owner 12-09)", async () => {
    const qc = {
      ...SAMPLE_ANSWER,
      facts: [], subjects: [], cited: [], evidence: [],
      direct_answer: "**All 10 batches passed release, but 3 of them had 24-hour viscosity below the lowest limit on record (2,500 cps).**\n\n" +
        "| Batch | Made | pH (24 h) | Viscosity (24 h), cps | Vs. 2,500\u20138,000 |\n|---|---|---|---|---|\n" +
        "| BC-1 | 28 Oct 2026 | 4.12 | 3,830 | In |\n| BC-2 | 17 Sep 2026 | 4.39 | 2,190 | Low |\n" +
        "| BC-3 | 31 Jul 2026 | 4.00 | 2,270 | Low |\n| BC-4 | 8 May 2026 | 4.27 | 3,680 | In |\n| BC-5 | 13 Mar 2026 | 4.34 | 2,240 | Low |\n",
    } as unknown as Answer;
    const table = extractTable(qc, undefined, undefined, undefined);
    const got = readingsChart(table, qc);
    expect(got?.chart.kind).toBe("line");
    expect(got?.chart.series[0].name).toBe("Viscosity (24 h), cps");          // the headline's metric, not pH
    expect(got?.chart.labels[0]).toMatch(/Mar 2026/);                          // oldest first
    expect(got?.reference).toMatchObject({ value: 2500, low: 2500, high: 8000 });
    expect(got?.finding).toBe("3 of 5 outside 2,500\u20138,000 cps");
    render(<AskDisplaySwitcher answer={qc} defaultView="chart" />);
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();
    // a reading column keeps its own case; a series keeps its decimals
    expect(human("pH (24 h)")).toBe("pH (24 h)");
    expect(sameDecimals(4, [4.12, 4, 4.39])).toBe("4.00");
  });
});



describe("Ask QoL 2 (owner 12-09): charts are the model's, the timeline speaks as the evidence", () => {
  const monthly = {
    ...SAMPLE_ANSWER,
    direct_answer: "Spend by month.",
    evidence: [],
    charts: [],
    cited: [{ about: "Spend per month", as_of: "2026-12-09", records: 3, columns: ["month", "spend"],
      rows: [["2026-09-01", "18400"], ["2026-10-01", "22150"], ["2026-11-01", "14250"]] }],
  } as unknown as Answer;

  it("makes no chart from a table's rows: the Chart tab is there only when the answer drew one", () => {
    const { unmount } = render(<AskDisplaySwitcher answer={monthly} />);
    expect(screen.getByTestId("display-tab-table")).toBeInTheDocument();
    expect(screen.queryByTestId("display-tab-chart")).toBeNull();
    unmount();
    const drawn = { ...monthly, charts: [{ kind: "bar", title: "Spend by month", labels: ["Sep", "Oct", "Nov"], series: [{ name: "Spend", values: [18400, 22150, 14250] }] }] } as unknown as Answer;
    render(<AskDisplaySwitcher answer={drawn} />);
    expect(screen.getByTestId("display-tab-chart")).toBeInTheDocument();
  });

  it("says a record once on the timeline, in the evidence's words, and a row's day as people read it", () => {
    const answer = {
      ...SAMPLE_ANSWER,
      direct_answer: "Two POs are late.",
      facts: [],
      cited: [{ about: "Late POs", as_of: "2026-12-09", records: 2, columns: ["po_number", "supplier", "needed_by", "ordered_on"],
        rows: [["PO7781", "Northwind Oils", "2026-11-27", "2026-10-02"], ["PO7790", "Northwind Oils", "2026-12-02", "2026-10-05"]] }],
      evidence: [{ handle: "bc://c/purchaseOrders/PO7781", system: "BC", kind: "Purchase order", title: "Purchase order PO7781 · Northwind Oils",
        when: "2026-11-27", excerpt: "Needed by 27 Nov 2026 · Open value 9006.67 CAD", opened: false }],
    } as unknown as Answer;
    render(<AskDisplaySwitcher answer={answer} defaultView="timeline" />);
    const panel = screen.getByTestId("display-panel-timeline");
    // PO7781 once: the evidence's entry, never a second row-made copy
    expect(panel.textContent!.split("PO7781").length - 1).toBe(1);
    expect(panel).toHaveTextContent("Needed by 27 Nov 2026 · Open value 9006.67 CAD");
    // PO7790 (not in the evidence) from its row: "Column value", the day in words, no "column:" dumps
    expect(panel).toHaveTextContent("PO7790");
    expect(panel).toHaveTextContent(/Ordered on 5 Oct 2026/);
    expect(panel).not.toHaveTextContent(/Ordered on:/);
  });
});
