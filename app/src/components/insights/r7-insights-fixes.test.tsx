import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { InsightInfo, InsightList, InsightResult } from "@/lib/types";

const getInsight = vi.fn();
const saveInsight = vi.fn();
const deleteInsight = vi.fn();
const setInsightSchedule = vi.fn();
const readInsightFiltered = vi.fn();
const proposeMeasureCandidate = vi.fn();
const getMemory = vi.fn();
const saveMemory = vi.fn();
const forgetMemory = vi.fn();
const sendNoteFeedback = vi.fn();
const streamWhy = vi.fn();
const getMeasureCandidates = vi.fn();
const createAssistWorkflow = vi.fn();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/insights",
}));

vi.mock("@/lib/api", () => ({
  getInsight: (...a: unknown[]) => getInsight(...a),
  saveInsight: (...a: unknown[]) => saveInsight(...a),
  deleteInsight: (...a: unknown[]) => deleteInsight(...a),
  setInsightSchedule: (...a: unknown[]) => setInsightSchedule(...a),
  readInsightFiltered: (...a: unknown[]) => readInsightFiltered(...a),
  proposeMeasureCandidate: (...a: unknown[]) => proposeMeasureCandidate(...a),
  getMemory: (...a: unknown[]) => getMemory(...a),
  saveMemory: (...a: unknown[]) => saveMemory(...a),
  forgetMemory: (...a: unknown[]) => forgetMemory(...a),
  sendNoteFeedback: (...a: unknown[]) => sendNoteFeedback(...a),
  streamWhy: (...a: unknown[]) => streamWhy(...a),
  getMeasureCandidates: (...a: unknown[]) => getMeasureCandidates(...a),
  approveMeasureCandidate: vi.fn(),
  dismissMeasureCandidate: vi.fn(),
  createAssistWorkflow: (...a: unknown[]) => createAssistWorkflow(...a),
  getObserved: vi.fn().mockResolvedValue({ available: true, days: [], failures: [] }),
  getGaps: vi.fn().mockResolvedValue({ on: true, gaps: [] }),
  getAssistWorkflows: vi.fn().mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] }),
  getFeedback: vi.fn().mockResolvedValue({ entries: [], all_readers: false }),
  getAllFeedback: vi.fn().mockResolvedValue({ entries: [], all_readers: false }),
  getInsightNews: vi.fn().mockResolvedValue({ items: [] }),
  putAwayInsightNews: vi.fn().mockResolvedValue(undefined),
  setFeedbackStatus: vi.fn(),
}));

import { extractKpiSummary } from "./bento-layout";
import { CreateInsightModal } from "./create-insight-modal";
import { InsightsDashboard, MAX_CONCURRENT_INSIGHT_FETCHES, NEAR_MARGIN, scheduleInsightFetch } from "./dashboard";
import { DeepResearchPanel, MCP_TIMEOUT_MS, formatForecastTable } from "./deep-research";
import { GENIE_INSTRUCTIONS_LOCAL_KEY, GenieSpaceDrawer } from "./genie-space-drawer";
import { InsightsAsk } from "./ask-here";
import { OntologyAndMeasuresPanel, buildOntologyGraph, buildNormalizedMeasures, formatSourceLabel } from "./ontology-map";
import { WhyDidItChange, dedupeWhyRanking, formatWhyDimension } from "./why";
import { WidgetLibraryDrawer } from "./widget-library-drawer";
import { ChartView } from "@/components/charts/chart-view";

const baseTile: InsightInfo = {
  id: "customers_by_mail",
  title: "Customers by mail",
  about: "Email counts per customer",
  group: "Sales",
  saved: false,
  question: null,
  schedule: "",
  notify: "never",
  chart: { kind: "bar", x: "customer", y: ["mail_count"] },
};

beforeEach(() => {
  window.localStorage.clear();
  getInsight.mockReset();
  saveInsight.mockReset();
  getMemory.mockReset().mockResolvedValue({ available: false, items: [] });
  saveMemory.mockReset();
  forgetMemory.mockReset();
  sendNoteFeedback.mockReset().mockResolvedValue({ ok: true });
  streamWhy.mockReset();
  getMeasureCandidates.mockReset().mockResolvedValue({ can_review: true, total: 0, candidates: [] });
  createAssistWorkflow.mockReset();
});

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("R7 Insights, Charts, Genie & Lineage Fixes", () => {
  it("P0-3: CreateInsightModal applies pointer-events-auto, keeps error banner above scroll body, and pads bottom controls", async () => {
    saveInsight.mockRejectedValueOnce(new Error("Invalid SQL syntax"));
    render(
      <CreateInsightModal
        open
        onClose={vi.fn()}
        onAddTile={vi.fn()}
        items={[baseTile]}
        initialMode="custom"
        initialPrompt="Monthly revenue"
        initialSql="SELECT broken"
      />,
    );

    const backdrop = screen.getByTestId("create-insight-modal");
    expect(backdrop.className).toContain("pointer-events-auto");
    expect(backdrop.firstElementChild?.className).toContain("pointer-events-auto");

    // Submit failing custom SQL to trigger error banner above the fold
    fireEvent.click(screen.getByTestId("create-insight-submit"));
    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toBeTruthy();
    // Error alert sits outside (before) the overflow-y-auto scrollable body so it is never buried below fold
    const scrollBody = backdrop.querySelector(".overflow-y-auto.pb-6");
    expect(scrollBody).toBeTruthy();
    expect(scrollBody?.contains(alert)).toBe(false);
  });

  it("P0-3: Explore concurrency limiter caps simultaneous getInsight fetches at 4 and tightens NEAR_MARGIN", async () => {
    expect(NEAR_MARGIN).toBe("240px 0px");
    expect(MAX_CONCURRENT_INSIGHT_FETCHES).toBe(4);

    let inFlight = 0;
    let maxObserved = 0;
    const resolvers: Array<() => void> = [];

    const promises = Array.from({ length: 16 }, () => {
      const ctl = new AbortController();
      return scheduleInsightFetch(
        ctl.signal,
        () =>
          new Promise<string>((resolve) => {
            inFlight += 1;
            maxObserved = Math.max(maxObserved, inFlight);
            resolvers.push(() => {
              inFlight -= 1;
              resolve("ok");
            });
          }),
      );
    });

    expect(maxObserved).toBe(4);
    expect(inFlight).toBe(4);

    while (resolvers.length > 0) {
      const next = resolvers.shift();
      next?.();
      await Promise.resolve();
      await Promise.resolve();
    }

    const all = await Promise.all(promises);
    expect(all).toHaveLength(16);
    expect(maxObserved).toBe(4);
  });

  it("P0-6: Anomalies falls back cleanly to local statistical check on 8s AbortController timeout & Forecast puts forecast periods first", async () => {
    // 1. Forecast table ordering, number formatting, and multi-currency separation
    const formatted = formatForecastTable(
      ["month", "currency", "value", "kind"],
      [
        ["2023-01-01", "CAD", "120000.5", "actual"],
        ["2026-11-01", "CAD", "410000.12", "actual"],
        ["2026-12-01", "CAD", "461395.19", "forecast"],
        ["2027-01-01", "CAD", "475000.00", "forecast"],
        ["2026-11-01", "USD", "88000.5", "actual"],
        ["2026-12-01", "USD", "95123.45", "forecast"],
      ],
    );
    expect(formatted.sections?.map((s) => s.label)).toEqual(["CAD", "USD"]);
    // Forecast periods appear at the TOP of each currency section (never buried beneath 2023 history)
    expect(formatted.sections?.[0].rows[0][0]).toBe("Jan 2027");
    expect(formatted.sections?.[0].rows[0][2]).toBe("Forecast");
    expect(formatted.sections?.[0].rows[1][0]).toBe("Dec 2026");
    expect(formatted.sections?.[0].rows[1][1]).toBe("461,395.19 CAD");
    expect(formatted.sections?.[1].rows[0][0]).toBe("Dec 2026");
    expect(formatted.sections?.[1].rows[0][1]).toBe("95,123.45 USD");

    // 2. AbortController 8s timeout fallback on hanging /api/mcp Anomalies call
    vi.useFakeTimers();
    const fetchSpy = vi.spyOn(globalThis, "fetch").mockImplementation(
      (_url, init) =>
        new Promise((_resolve, reject) => {
          init?.signal?.addEventListener("abort", () => reject(new DOMException("Aborted", "AbortError")));
        }),
    );

    const measureItem: InsightInfo = {
      ...baseTile,
      id: "measure_revenue",
      title: "Revenue invoiced",
      measure: {
        id: "revenue",
        name: "Revenue invoiced",
        definition: "Net revenue",
        owner: "Finance",
        version: "v1",
        defined_on: "2026-11-01",
      },
    };
    const data: InsightResult = {
      ...measureItem,
      sql: "SELECT month, value FROM biz.sales_invoices",
      columns: ["month", "value"],
      rows: [
        ["2026-06", "100"],
        ["2026-07", "102"],
        ["2026-08", "101"],
        ["2026-09", "103"],
        ["2026-10", "100"],
        ["2026-11", "340"],
      ],
      row_count: 6,
      people: [],
      truncated: false,
      as_of: "2026-11-28",
      read_at: "2026-11-28T10:00:00Z",
      drawn: {
        kind: "line",
        title: "Revenue invoiced",
        x: "month",
        labels: ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"],
        series: [{ name: "value", values: [100, 102, 101, 103, 100, 340] }],
      },
    };

    render(<DeepResearchPanel item={measureItem} data={data} />);
    fireEvent.click(screen.getByTestId("research-anomalies-measure_revenue"));
    expect(fetchSpy).toHaveBeenCalledTimes(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(MCP_TIMEOUT_MS + 50);
    });

    expect(screen.getByTestId("deep-anomalies-measure_revenue").textContent).toContain("statistically unusual period");
    expect(screen.getByTestId("deep-anomalies-measure_revenue").textContent).toContain("2026-11");
  });

  it("P1-3: extractKpiSummary skips period-over-period delta on categorical bar charts and appends % on rate metrics", () => {
    const categoricalResult: InsightResult = {
      ...baseTile,
      sql: "SELECT customer, mail_count FROM biz.mail",
      columns: ["customer", "mail_count"],
      rows: [
        ["Apex Foods (Ontario)", "48"],
        ["Saint Jo", "12"],
        ["Zeta Markets", "5"],
      ],
      row_count: 3,
      people: [],
      truncated: false,
      as_of: "2026-11-28",
      read_at: "2026-11-28T10:00:00Z",
      drawn: {
        kind: "bar",
        title: "Customers by mail",
        x: "customer",
        labels: ["Apex Foods (Ontario)", "Saint Jo", "Zeta Markets"],
        series: [{ name: "mail_count", values: [48, 12, 5] }],
      },
    };
    const catKpi = extractKpiSummary(baseTile, categoricalResult);
    expect(catKpi).not.toBeNull();
    expect(catKpi?.label).toBe("Apex Foods (Ontario)");
    expect(catKpi?.headline).toBe("48");
    expect(catKpi?.deltaPct).toBeNull();
    expect(catKpi?.deltaLabel).toBeNull();

    const rateTile: InsightInfo = {
      ...baseTile,
      id: "measure_batch_reject_rate",
      title: "Batch reject rate",
      chart: { kind: "line", x: "month", y: ["reject_rate"] },
    };
    const rateResult: InsightResult = {
      ...rateTile,
      sql: "SELECT month, reject_rate FROM biz.batches",
      columns: ["month", "reject_rate"],
      rows: [
        ["2026-10", "3.5"],
        ["2026-11", "4.2"],
      ],
      row_count: 2,
      people: [],
      truncated: false,
      as_of: "2026-11-28",
      read_at: "2026-11-28T10:00:00Z",
      drawn: {
        kind: "line",
        title: "Batch reject rate",
        x: "month",
        labels: ["2026-10", "2026-11"],
        series: [{ name: "reject_rate", values: [3.5, 4.2] }],
      },
    };
    const rateKpi = extractKpiSummary(rateTile, rateResult);
    expect(rateKpi?.headline).toBe("4.2%");
    expect(rateKpi?.deltaPct).toBeCloseTo(20, 1);
  });

  it("P1-4: WhyDidItChange humanizes customer_party -> Customer, deduplicates aliases, and pads/aligns table cells", async () => {
    expect(formatWhyDimension("customer_party")).toBe("Customer");
    const deduped = dedupeWhyRanking([
      { dimension: "customer_party", parts: "12", parts_for_half: "2", top_part: "Metro", top_change: "-12500.5", top_share_of_change_pct: "42.3", whole_change: "-30000", unknown_parts: "0", concentration_pct: "16.7" },
      { dimension: "customer", parts: "12", parts_for_half: "2", top_part: "Metro", top_change: "-12500.5", top_share_of_change_pct: "42.3", whole_change: "-30000", unknown_parts: "0", concentration_pct: "16.7" },
    ]);
    expect(deduped).toHaveLength(1);

    streamWhy.mockImplementation(async (_id: string, on: (s: unknown) => void) => {
      on({
        step: 2,
        of: 3,
        says: "Which dimension holds the change",
        answer: "Customer drove the change.",
        ranking: [
          { dimension: "customer_party", parts: "12", parts_for_half: "2", top_part: "Metro", top_change: "-12500.5", top_share_of_change_pct: "42.3", whole_change: "-30000", unknown_parts: "0", concentration_pct: "16.7" },
          { dimension: "customer", parts: "12", parts_for_half: "2", top_part: "Metro", top_change: "-12500.5", top_share_of_change_pct: "42.3", whole_change: "-30000", unknown_parts: "0", concentration_pct: "16.7" },
        ],
      });
    });

    render(<WhyDidItChange id="measure_revenue" testId="why" autoStart />);
    const table = await screen.findByTestId("why-ranking");
    const bodyRows = table.querySelectorAll("tbody tr");
    expect(bodyRows).toHaveLength(1);
    expect(table.textContent).toContain("-12,500.50");
    expect(table.textContent).toContain("42.3%");
    const cells = bodyRows[0].querySelectorAll("td");
    expect(cells[0].className).toContain("px-3");
    expect(cells[0].className).toContain("py-2");
    expect(cells[2].className).toContain("text-right");
  });

  it("P1-9: OntologyAndMeasuresPanel uses type=text on search, humanizes biz.records:Receipt, and centers inspected measure", () => {
    expect(formatSourceLabel("biz.records:Receipt")).toBe("Receipt records");
    expect(formatSourceLabel("records:PurchaseOrder")).toBe("Purchase Order records");
    expect(formatSourceLabel("biz.sales_invoices")).toBe("Sales invoices");
    expect(formatSourceLabel("biz.sales_invoice_lines")).toBe("Sales invoice lines");

    const measures: NonNullable<InsightList["measures"]> = Array.from({ length: 7 }, (_, i) => ({
      id: `m_${i + 1}`,
      name: `Measure ${i + 1}`,
      definition: `Definition ${i + 1}`,
      owner: "Operations",
      unit: "count",
      source: i === 6 ? "records:Receipt" : `view_${i + 1}`,
      dimensions: ["month"],
      period: "last 30 days",
      ask: `Show measure ${i + 1}`,
    }));
    const norm = buildNormalizedMeasures(measures, []);
    const centered = buildOntologyGraph(norm, [], new Set(), "All", "", "m_7");
    const measureNodes = centered.nodes.filter((n) => n.id.startsWith("measure:"));
    expect(measureNodes[3].id).toBe("measure:m_7");
    expect(centered.nodes.some((n) => n.title === "Receipt records")).toBe(true);

    render(
      <OntologyAndMeasuresPanel
        measures={measures}
        items={[]}
        canvasIdSet={new Set()}
        onToggleCanvas={vi.fn()}
        onJumpToTile={vi.fn()}
      />,
    );
    const search = screen.getByTestId("ontology-search") as HTMLInputElement;
    expect(search.type).toBe("text");
    expect(screen.getByTestId("measures-catalog-table").textContent).toContain("Receipt records");
    expect(screen.getByTestId("measures-catalog-table").textContent).not.toContain("biz.records:Receipt");
  });

  it("P1-1, P1-7, P2: Customize hides tile-foot, table hides row_count/unread_cells, time-series says Show last 8, measureView shows Chart/Table toggle, and domain pills wrap cleanly", async () => {
    const timeItem: InsightInfo = {
      id: "monthly_orders",
      title: "Monthly orders",
      about: "Orders per month",
      group: "Sales",
      saved: false,
      question: null,
      schedule: "",
      notify: "never",
      chart: { kind: "line", x: "month", y: ["orders"] },
    };
    const synthMeasureItem: InsightInfo = {
      id: "measure_shipped",
      title: "Units shipped",
      about: "Units shipped per month",
      group: "Measures: Operations",
      saved: false,
      question: null,
      schedule: "",
      notify: "never",
      chart: null,
      measure: {
        id: "shipped",
        name: "Units shipped",
        definition: "Shipped units",
        owner: "Operations",
        version: "v1",
        defined_on: "2026-11-01",
      },
    };
    const timeResult: InsightResult = {
      ...timeItem,
      sql: "SELECT month, orders, row_count, unread_cells FROM biz.orders",
      columns: ["month", "orders", "row_count", "unread_cells"],
      rows: Array.from({ length: 12 }, (_, i) => [
        `2026-${String(i + 1).padStart(2, "0")}-01`,
        String(100 + i * 5),
        "99",
        "3",
      ]),
      row_count: 12,
      people: [],
      truncated: false,
      as_of: "2026-11-28",
      read_at: "2026-11-28T10:00:00Z",
      drawn: {
        kind: "line",
        title: "Monthly orders",
        x: "month",
        labels: Array.from({ length: 12 }, (_, i) => `2026-${String(i + 1).padStart(2, "0")}`),
        series: [{ name: "orders", values: Array.from({ length: 12 }, (_, i) => 100 + i * 5) }],
      },
    };
    const synthMeasureResult: InsightResult = {
      ...synthMeasureItem,
      sql: "SELECT month, value FROM biz.shipments",
      columns: ["month", "value"],
      rows: [
        ["2026-09-01", "210"],
        ["2026-10-01", "240"],
        ["2026-11-01", "275"],
      ],
      row_count: 3,
      people: [],
      truncated: false,
      as_of: "2026-11-28",
      read_at: "2026-11-28T10:00:00Z",
      drawn: null,
    };

    const list: InsightList = {
      scope: "everyone",
      saving: true,
      items: [timeItem, synthMeasureItem],
    };

    const { rerender } = render(
      <InsightsDashboard
        list={list}
        onChanged={vi.fn()}
        feed={{
          monthly_orders: { result: timeResult },
          measure_shipped: { result: synthMeasureResult },
        }}
        streaming={false}
        editing={false}
      />,
    );

    // P2: measureView-synthesized measure tile exposes Chart / Table toggle
    expect(screen.getByTestId("tile-view-toggle-measure_shipped")).toBeTruthy();

    // P2: Chronological time series says "Show last 8" after clicking "Show all 12"
    fireEvent.click(screen.getByText("Show all 12"));
    expect(screen.getByText("Show last 8")).toBeTruthy();

    // P2: Switching to Table view hides internal row_count & unread_cells columns
    const toggle = screen.getByTestId("tile-view-toggle-monthly_orders");
    fireEvent.click(toggle.querySelectorAll("button")[1]);
    const table = await screen.findByTestId("tile-table-monthly_orders");
    expect(table.textContent).not.toContain("Row count");
    expect(table.textContent).not.toContain("Unread cells");
    expect(table.textContent).toContain("Orders");

    // P1-1: In Customize mode (editing=true), tile-foot is hidden so S/M/L/Full never collides with Details / Show all
    rerender(
      <InsightsDashboard
        list={list}
        onChanged={vi.fn()}
        feed={{
          monthly_orders: { result: timeResult },
          measure_shipped: { result: synthMeasureResult },
        }}
        streaming={false}
        editing
      />,
    );
    expect(screen.getByTestId("tile-resize-monthly_orders")).toBeTruthy();
    expect(document.querySelector(".tile-foot")).toBeNull();

    // P1-7: Widget library domain tabs wrap without horizontal clipping
    render(
      <WidgetLibraryDrawer
        open
        onClose={vi.fn()}
        allItems={[timeItem, synthMeasureItem]}
        canvasIdSet={new Set()}
        onToggleCanvas={vi.fn()}
        onResetCurated={vi.fn()}
      />,
    );
    const domainGroup = screen.getByRole("group", { name: "Filter widgets by domain" });
    expect(domainGroup.className).toContain("flex-wrap");
  });

  it("P2: Genie Space shows consistent workspace badge & InsightsAsk omits subjectless refinement chips before first turn", async () => {
    window.localStorage.setItem(
      GENIE_INSTRUCTIONS_LOCAL_KEY,
      JSON.stringify([{ id: "local-1", text: "Exclude test invoices", at: "2026-11-28T00:00:00Z", source: "local" }]),
    );
    render(
      <GenieSpaceDrawer
        open
        onClose={vi.fn()}
        list={{ scope: "everyone", saving: true, items: [baseTile], measures: [] }}
        onRunQuestion={vi.fn()}
        onJumpToTile={vi.fn()}
      />,
    );
    await waitFor(() => expect(screen.getByText("Exclude test invoices")).toBeTruthy());
    expect(screen.queryByText("Saved locally")).toBeNull();
    expect(screen.getAllByText("Saved for this workspace").length).toBeGreaterThanOrEqual(1);

    render(<InsightsAsk onPinned={vi.fn()} />);
    expect(screen.queryByText("Compare vs prior period")).toBeNull();
    expect(screen.queryByText("Top 10 only")).toBeNull();
  });

  it("P2-1: 6-col horizontal bar charts place top bar value labels (28k, 337k) cleanly outside to the right of bar tips", () => {
    const rectSpy = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
      width: 460,
      height: 300,
      x: 0,
      y: 0,
      top: 0,
      left: 0,
      right: 460,
      bottom: 300,
      toJSON: () => ({}),
    });
    try {
      const { container } = render(
        <ChartView
          chart={{
            kind: "bar",
            title: "Receivables to chase",
            x: "customer",
            labels: [],
            series: [],
            spec: { kind: "bar", x: "customer", y: ["overdue"], facet: "currency", horizontal: true },
            panels: [
              {
                title: "CAD",
                labels: ["Margin Global", "Sahajan Inc.", "Imperial Dade"],
                series: [{ name: "overdue", values: [28400, 18200, 15100] }],
              },
              {
                title: "USD",
                labels: ["A1 American", "Amazon Warehouse", "Pet Supplies Plus"],
                series: [{ name: "overdue", values: [337000, 227000, 96000] }],
              },
            ],
          }}
        />,
      );
      const svgs = Array.from(container.querySelectorAll("svg[data-chart-svg]"));
      expect(svgs).toHaveLength(2);
      for (const [idx, expectedText] of [
        [0, "28k"],
        [1, "337k"],
      ] as const) {
        const svg = svgs[idx];
        const vbW = Number((svg.getAttribute("viewBox") ?? "").split(/\s+/)[2]);
        const bars = Array.from(svg.querySelectorAll("rect.chart-bar-h"));
        const topBar = bars[0];
        const barRight = Number(topBar.getAttribute("x")) + Number(topBar.getAttribute("width"));
        const valText = Array.from(svg.querySelectorAll("text.chart-value")).find(
          (t) => t.textContent === expectedText,
        );
        expect(valText).toBeTruthy();
        expect(valText!.getAttribute("text-anchor")).toBe("start");
        const textX = Number(valText!.getAttribute("x"));
        expect(textX).toBeGreaterThanOrEqual(barRight + 4);
        expect(textX + expectedText.length * 6.5).toBeLessThanOrEqual(vbW);
      }
    } finally {
      rectSpy.mockRestore();
    }
  });
});
