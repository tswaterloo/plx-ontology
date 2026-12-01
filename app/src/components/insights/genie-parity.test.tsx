import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { InsightInfo, InsightList, InsightResult } from "@/lib/types";

const getMemory = vi.fn();
const saveMemory = vi.fn();
const forgetMemory = vi.fn();
const sendNoteFeedback = vi.fn();
const getInsight = vi.fn();

vi.mock("@/lib/api", () => ({
  getMemory: (...a: unknown[]) => getMemory(...a),
  saveMemory: (...a: unknown[]) => saveMemory(...a),
  forgetMemory: (...a: unknown[]) => forgetMemory(...a),
  sendNoteFeedback: (...a: unknown[]) => sendNoteFeedback(...a),
  getInsight: (...a: unknown[]) => getInsight(...a),
  getObserved: vi.fn().mockResolvedValue({ available: true, days: [], failures: [] }),
  getGaps: vi.fn().mockResolvedValue({ on: true, gaps: [] }),
  getAssistWorkflows: vi.fn().mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] }),
  getMeasureCandidates: vi.fn().mockResolvedValue({ candidates: [], counts: { pending: 0, approved: 0, dismissed: 0 }, total: 0, can_review: true }),
  getFeedback: vi.fn().mockResolvedValue({ entries: [], all_readers: false }),
  getAllFeedback: vi.fn().mockResolvedValue({ entries: [], all_readers: false }),
  getInsightNews: vi.fn().mockResolvedValue({ items: [] }),
  putAwayInsightNews: vi.fn().mockResolvedValue(undefined),
  readInsightFiltered: vi.fn(),
  setInsightSchedule: vi.fn(),
  deleteInsight: vi.fn(),
  saveInsight: vi.fn(),
  proposeMeasureCandidate: vi.fn(),
  setFeedbackStatus: vi.fn(),
}));

import { BENCHMARKS_STORAGE_KEY } from "./benchmarks-panel";
import { DeepResearchPanel, computeLocalAnomalies, computeLocalForecast } from "./deep-research";
import { GenieSpaceDrawer } from "./genie-space-drawer";
import { SqlLineageInspector, extractSqlSources } from "./sql-lineage";
import { buildFollowUpChips } from "./tile-follow-up";
import { InsightsDashboard } from "./dashboard";

const measureItem: InsightInfo = {
  id: "measure_revenue",
  title: "Revenue invoiced",
  about: "Net line revenue on posted sales invoices.",
  group: "Measures: Finance",
  saved: false,
  question: "Show monthly revenue invoiced",
  schedule: "",
  notify: "never",
  chart: { kind: "line", x: "month", y: ["value"] },
  measure: {
    id: "revenue",
    name: "Revenue invoiced",
    definition: "Net line revenue on posted sales invoices.",
    owner: "Finance",
    version: "v2",
    defined_on: "2026-11-23",
  },
};

const sampleResult: InsightResult = {
  ...measureItem,
  sql: "SELECT month, sum(net_amount) AS value FROM biz.sales_invoices JOIN biz.customers ON customer_id = id GROUP BY 1",
  columns: ["month", "value"],
  rows: [
    ["2026-06-01", "100"],
    ["2026-07-01", "105"],
    ["2026-08-01", "102"],
    ["2026-09-01", "108"],
    ["2026-10-01", "104"],
    ["2026-11-01", "340"],
  ],
  people: [null, null, null, null, null, null],
  row_count: 6,
  truncated: false,
  as_of: "2026-11-25",
  read_at: "2026-11-28T18:00:00Z",
  drawn: {
    kind: "line",
    title: "Revenue invoiced",
    x: "month",
    labels: ["2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"],
    series: [{ name: "value", values: [100, 105, 102, 108, 104, 340] }],
    currency: "USD",
    as_of: "2026-11-25",
    sql: "SELECT month, sum(net_amount) AS value FROM biz.sales_invoices GROUP BY 1",
  },
};

beforeEach(() => {
  window.localStorage.clear();
  getMemory.mockReset().mockResolvedValue({
    available: true,
    items: [{ id: 10, kind: "instruction", text: "Fiscal year starts Jan 1.", at: "2026-11-20T00:00:00Z" }],
  });
  saveMemory.mockReset().mockImplementation(async (body: { text: string }) => ({
    id: 11,
    kind: "instruction",
    text: body.text,
    at: "2026-11-28T00:00:00Z",
  }));
  forgetMemory.mockReset().mockResolvedValue(undefined);
  sendNoteFeedback.mockReset().mockResolvedValue({ ok: true, feedback_id: "fb-9" });
  getInsight.mockReset().mockResolvedValue(sampleResult);
});

describe("Genie Parity: Verified SQL & Query Lineage Inspector", () => {
  it("extracts SQL source tables cleanly when work.views is absent", () => {
    expect(extractSqlSources(sampleResult.sql, null)).toEqual(["biz.sales_invoices", "biz.customers"]);
    expect(extractSqlSources(sampleResult.sql, ["sales_invoices"])).toEqual(["sales_invoices"]);
  });

  it("shows Verified asset badge, queried sources, row count, and Copy SQL", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    render(<SqlLineageInspector item={measureItem} data={sampleResult} sqlExpandedDefault />);
    expect(screen.getByTestId("trusted-asset-badge-measure_revenue")).toHaveTextContent("Verified asset");
    expect(screen.getByTestId("lineage-rows-measure_revenue")).toHaveTextContent("6 rows");
    expect(screen.getByText("biz.sales_invoices")).toBeTruthy();
    expect(screen.getByText("biz.customers")).toBeTruthy();

    fireEvent.click(screen.getByTestId("copy-sql-measure_revenue"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(sampleResult.sql));
    expect(screen.getByTestId("copy-sql-measure_revenue")).toHaveTextContent("Copied SQL");
  });
});

describe("Genie Parity: Deep Research (Forecast, Anomalies) & Feedback Loop", () => {
  it("computes local linear-trend forecast and z-score anomalies cleanly", () => {
    const fc = computeLocalForecast(sampleResult);
    expect(fc).not.toBeNull();
    expect(fc?.rows).toHaveLength(3);

    const anom = computeLocalAnomalies(sampleResult);
    expect(anom).not.toBeNull();
    expect(anom?.summary).toContain("1 statistically unusual period");
    expect(anom?.rows[0][0]).toBe("2026-11");
  });

  it("records thumbs-up verification into Benchmarks storage and submits feedback", async () => {
    render(<DeepResearchPanel item={measureItem} data={sampleResult} />);
    fireEvent.click(screen.getByTestId("tile-feedback-up-measure_revenue"));

    await waitFor(() => expect(sendNoteFeedback).toHaveBeenCalledTimes(1));
    const stored = JSON.parse(window.localStorage.getItem(BENCHMARKS_STORAGE_KEY) || "{}");
    expect(stored.verdicts["measure_check_revenue"]?.status).toBe("verified");
    expect(screen.getByTestId("tile-feedback-status-measure_revenue")).toHaveTextContent("Marked accurate");
  });

  it("allows flagging an inaccurate chart with a note that syncs to Benchmarks and Feedback", async () => {
    render(<DeepResearchPanel item={measureItem} data={sampleResult} />);
    fireEvent.click(screen.getByTestId("tile-feedback-down-measure_revenue"));
    const input = screen.getByLabelText("Accuracy issue note");
    fireEvent.change(input, { target: { value: "Excludes credit memos" } });
    fireEvent.click(screen.getByText("Submit flag"));

    await waitFor(() => expect(sendNoteFeedback).toHaveBeenCalledTimes(1));
    expect(sendNoteFeedback.mock.calls[0][0].note).toContain("Excludes credit memos");
    const stored = JSON.parse(window.localStorage.getItem(BENCHMARKS_STORAGE_KEY) || "{}");
    expect(stored.verdicts["measure_check_revenue"]?.status).toBe("flagged");
  });
});

describe("Genie Parity: Conversational Follow-Up Chips", () => {
  it("derives dimension-aware refinement chips from measure metadata", () => {
    const chips = buildFollowUpChips(measureItem, sampleResult, ["month", "customer"]);
    expect(chips[0]).toBe("Break down by customer");
    expect(chips).toContain("Last 90 days");
    expect(chips).toContain("Compare vs prior period");
    expect(chips).toContain("Top 10 only");
    expect(chips).toContain("Why did this change?");
  });
});

describe("Genie Parity: Genie Space Drawer (Instructions, Sample Questions, Glossary)", () => {
  const list: InsightList = {
    scope: "everyone",
    saving: true,
    items: [measureItem],
    measures: [
      {
        id: "revenue",
        name: "Revenue invoiced",
        definition: "Net line revenue on posted sales invoices.",
        owner: "Finance",
        unit: "money",
        source: "sales_invoices",
        dimensions: ["customer", "month"],
        period: "last 12 months",
        ask: "Show monthly revenue invoiced by currency",
      },
    ],
  };

  it("loads and adds domain instructions via memory API and runs sample questions in 1 click", async () => {
    const onRunQuestion = vi.fn();
    const onClose = vi.fn();
    render(
      <GenieSpaceDrawer
        open
        onClose={onClose}
        list={list}
        onRunQuestion={onRunQuestion}
        onJumpToTile={vi.fn()}
      />,
    );

    await waitFor(() => expect(screen.getByText("Fiscal year starts Jan 1.")).toBeTruthy());
    fireEvent.change(screen.getByTestId("genie-instruction-input"), {
      target: { value: "Exclude cancelled POs from late counts." },
    });
    fireEvent.click(screen.getByTestId("genie-instruction-submit"));
    await waitFor(() => expect(saveMemory).toHaveBeenCalledWith({ kind: "instruction", text: "Exclude cancelled POs from late counts." }));
    await waitFor(() => expect(screen.getByText("Exclude cancelled POs from late counts.")).toBeTruthy());

    fireEvent.click(screen.getByTestId("genie-tab-questions"));
    fireEvent.click(screen.getByTestId("genie-sample-q-0"));
    expect(onRunQuestion).toHaveBeenCalledWith("Show monthly revenue invoiced by currency");
    expect(onClose).toHaveBeenCalled();
  });
});

describe("Genie Parity: Interactive Table Sorting & Search + Genie Space Button in Dashboard", () => {
  it("sorts and filters table rows live inside a table tile", async () => {
    const tableTile: InsightInfo = {
      id: "suppliers_open",
      title: "Open POs by supplier",
      about: "Open purchase orders grouped by supplier",
      group: "Purchasing",
      saved: false,
      question: null,
      schedule: "",
      notify: "never",
      chart: null,
    };
    const tableResult: InsightResult = {
      ...tableTile,
      sql: "SELECT supplier, open_pos FROM biz.purchase_orders",
      columns: ["supplier", "open_pos"],
      rows: [
        ["Alpha", "5"],
        ["Bravo", "18"],
        ["Charlie", "2"],
        ["Delta", "11"],
        ["Echo", "7"],
        ["Foxtrot", "24"],
      ],
      people: [null, null, null, null, null, null],
      row_count: 6,
      truncated: false,
      as_of: "2026-11-28",
      read_at: "2026-11-28T18:00:00Z",
      drawn: null,
    };

    render(
      <InsightsDashboard
        list={{ scope: "everyone", saving: true, items: [tableTile] }}
        onChanged={vi.fn()}
        feed={{ suppliers_open: { result: tableResult } }}
        streaming={false}
      />,
    );

    expect(screen.getByTestId("genie-one-guide-btn")).toBeTruthy();
    const search = screen.getByTestId("table-search-suppliers_open");
    fireEvent.change(search, { target: { value: "Fox" } });
    expect(screen.getByText("Showing 1 of 6 rows")).toBeTruthy();
    expect(screen.getByText("Foxtrot")).toBeTruthy();
    expect(screen.queryByText("Alpha")).toBeNull();

    fireEvent.change(search, { target: { value: "" } });
    fireEvent.click(screen.getByTestId("table-sort-suppliers_open-open_pos"));
    const bodyRows = screen.getByTestId("tile-table-suppliers_open").querySelectorAll("tbody tr");
    expect(bodyRows[0].textContent).toContain("Foxtrot");
  });
});

describe("Genie One UX Unification: Command Strip, Workspace Tabs & 1-Click Tile Actions", () => {
  it("renders the Genie One command strip with Ask Genie / Deep Research Agent mode toggle and 1-click workspace tabs", async () => {
    const list: InsightList = {
      scope: "everyone",
      saving: true,
      items: [measureItem],
      measures: [
        {
          id: "revenue",
          name: "Revenue invoiced",
          definition: "Net line revenue on posted sales invoices.",
          owner: "Finance",
          version: "v2",
          unit: "money",
          source: "sales_invoice_lines",
          dimensions: ["customer", "month"],
          period: "last 30 days",
          ask: "Why did revenue change last month?",
        },
      ],
    };

    render(
      <InsightsDashboard
        list={list}
        onChanged={vi.fn()}
        feed={{ measure_revenue: { result: sampleResult } }}
        streaming={false}
      />,
    );

    // Genie One Command Strip + mode toggle + smart chips
    expect(screen.getByTestId("genie-one-command-strip")).toBeTruthy();
    expect(screen.getByTestId("genie-mode-ask")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("genie-one-chips")).toHaveTextContent("Show Revenue invoiced by month");

    // Switch to Deep Research Agent mode
    fireEvent.click(screen.getByTestId("genie-mode-agent"));
    expect(screen.getByTestId("genie-mode-agent")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("genie-one-chips")).toHaveTextContent("Forecast Revenue invoiced next 3 months");

    // 1-click tile actions: Verified badge + version, SQL, and Deep Research
    expect(screen.getByTestId("verified-pill-measure_revenue")).toHaveTextContent("Verified · v2");
    expect(screen.getByTestId("tile-quick-sql-measure_revenue")).toHaveTextContent("SQL");
    expect(screen.getByTestId("tile-quick-research-measure_revenue")).toHaveTextContent("Research");

    // 1-click Benchmarks and Genie Agent workspace tabs
    fireEvent.click(screen.getByTestId("tab-benchmarks"));
    expect(await screen.findByTestId("benchmarks-workspace")).toBeTruthy();

    fireEvent.click(screen.getByTestId("tab-genie-agent"));
    expect(await screen.findByTestId("genie-agent-workspace")).toBeTruthy();
  });
});
