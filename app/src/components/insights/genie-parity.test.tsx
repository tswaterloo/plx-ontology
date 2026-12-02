import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { InsightInfo, InsightList, InsightResult } from "@/lib/types";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => "/insights",
}));

const getMemory = vi.fn();
const saveMemory = vi.fn();
const forgetMemory = vi.fn();
const sendNoteFeedback = vi.fn();
const getInsight = vi.fn();
const askMock = vi.fn();

// The reader: an owner/Team reader (ops) sees the builder's tools (Advanced, SQL); anyone else not.
const reader = vi.hoisted(() => ({ ops: true }));
vi.mock("@/components/auth", () => ({
  useAuth: () => ({ state: { status: "signed-in", me: { principal: "p", ops_reader: reader.ops } }, refresh: () => undefined }),
}));
vi.mock("@/lib/api", () => ({
  ask: (...a: unknown[]) => askMock(...a),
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

import { resetThreadStoreForTests } from "@/lib/thread";
import { InsightsAsk } from "./ask-here";
import { BENCHMARKS_STORAGE_KEY } from "./benchmarks-panel";
import { DeepResearchPanel, computeLocalAnomalies, computeLocalForecast } from "./deep-research";
import { GENIE_MODE_STORAGE_KEY, askRequestExtraForGenieMode, loadGenieMode } from "./genie-one-bar";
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
  window.sessionStorage.clear();
  resetThreadStoreForTests();
  askMock.mockReset();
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

  it("shows a Defined measure badge (no Verified until accuracy checks run), queried sources, row count, and Copy SQL", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    render(<SqlLineageInspector item={measureItem} data={sampleResult} sqlExpandedDefault />);
    expect(screen.getByTestId("trusted-asset-badge-measure_revenue")).toHaveTextContent("Defined measure");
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

    expect(screen.getByTestId("genie-one-guide-btn")).toHaveTextContent("Knowledge Store");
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

describe("Genie One UX Unification: 3-Mode Flash | Chat | Agent Mode, Knowledge Store & 1-Click Tile Actions", () => {
  it("renders the 3-mode switcher (Chat by default) with a one-line when-to-use, sample questions, and builder tools only for an owner/Team reader", async () => {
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

    expect(askRequestExtraForGenieMode("flash")).toEqual({ mode: "fast", deep: false });
    expect(askRequestExtraForGenieMode("chat")).toEqual({ mode: "auto", deep: false });
    expect(askRequestExtraForGenieMode("agent")).toEqual({ mode: "deep", deep: true });

    render(
      <InsightsDashboard
        list={list}
        onChanged={vi.fn()}
        feed={{ measure_revenue: { result: sampleResult } }}
        streaming={false}
      />,
    );

    // Genie One Command Strip defaults to the plain question flow (Chat); each mode says when to use it
    expect(screen.getByTestId("genie-one-command-strip")).toBeTruthy();
    expect(screen.getByTestId("genie-mode-chat")).toHaveAttribute("aria-checked", "true");
    expect(screen.getByTestId("genie-mode-hint")).toHaveTextContent("Use Chat for most questions");
    expect(screen.getByTestId("genie-one-chips")).toHaveTextContent("What were our sales last month?");
    expect(screen.getByTestId("genie-one-chips")).not.toHaveTextContent(/Show .* by month/);

    // Switch to Flash mode -> persists & updates the when-to-use line + quick lookup chips
    fireEvent.click(screen.getByTestId("genie-mode-flash"));
    expect(screen.getByTestId("genie-mode-flash")).toHaveAttribute("aria-checked", "true");
    expect(window.localStorage.getItem(GENIE_MODE_STORAGE_KEY)).toBe("flash");
    expect(loadGenieMode()).toBe("flash");
    expect(screen.getByTestId("genie-mode-hint")).toHaveTextContent("Use Flash when you want one number fast");
    expect(screen.getByTestId("genie-one-chips")).toHaveTextContent("Current Revenue invoiced total");

    // Switch to Agent Mode -> persists & updates the when-to-use line + playbook chips
    fireEvent.click(screen.getByTestId("genie-mode-agent"));
    expect(screen.getByTestId("genie-mode-agent")).toHaveAttribute("aria-checked", "true");
    expect(window.localStorage.getItem(GENIE_MODE_STORAGE_KEY)).toBe("agent");
    expect(screen.getByTestId("genie-mode-hint")).toHaveTextContent("Use Agent for why or what-next questions");
    expect(screen.getByTestId("genie-one-chips")).toHaveTextContent("Forecast Revenue invoiced next 3 months");
    fireEvent.click(screen.getByTestId("genie-mode-chat"));

    // An owner/Team reader: SQL on the tile, Explain
    expect(screen.getByTestId("verified-pill-measure_revenue")).toHaveTextContent("Definition v2");
    expect(screen.getByTestId("tile-quick-sql-measure_revenue")).toHaveTextContent("SQL");
    expect(screen.getByTestId("tile-quick-research-measure_revenue")).toHaveTextContent("Explain");

    // Knowledge Store drawer opens from GenieOneBar and wires Inspect -> GlassBoxInspector
    fireEvent.click(screen.getByTestId("genie-one-guide-btn"));
    expect(await screen.findByTestId("genie-knowledge-drawer")).toBeTruthy();
    fireEvent.click(screen.getByTestId("knowledge-tab-assets"));
    fireEvent.click(screen.getByTestId("knowledge-inspect-tile-measure_revenue"));
    expect(await screen.findByTestId("glass-box-inspector-measure_revenue")).toBeTruthy();

    // The one Advanced tab holds the builder's tools
    fireEvent.click(screen.getByTestId("tab-advanced"));
    fireEvent.click(screen.getByTestId("tab-benchmarks"));
    expect(await screen.findByTestId("benchmarks-workspace")).toBeTruthy();
  });

  it("a chart whose every amount the reader may not read says so instead of an empty table; one readable cell keeps it", () => {
    const withheld = (unread: (r: number) => number) => ({
      ...sampleResult,
      drawn: null,
      columns: ["month", "revenue_currency", "value", "row_count", "unread_cells"],
      rows: [["2026-10-01", null, null, "1365", String(unread(0))], ["2026-11-01", null, null, "1226", String(unread(1))]],
    }) as unknown as InsightResult;
    const { unmount } = render(
      <InsightsDashboard list={{ scope: "everyone", saving: true, items: [measureItem], measures: [] } as unknown as InsightList}
        onChanged={vi.fn()} feed={{ measure_revenue: { result: withheld((r) => (r === 0 ? 1365 : 1226)) } }} streaming={false} />,
    );
    fireEvent.click(screen.getByTestId("tab-all-views"));
    expect(screen.getByTestId("unmeasurable-measure_revenue")).toHaveTextContent("not shared with your account");
    unmount();
    render(
      <InsightsDashboard list={{ scope: "everyone", saving: true, items: [measureItem], measures: [] } as unknown as InsightList}
        onChanged={vi.fn()} feed={{ measure_revenue: { result: withheld((r) => (r === 0 ? 1365 : 0)) } }} streaming={false} />,
    );
    fireEvent.click(screen.getByTestId("tab-all-views"));
    expect(screen.queryByTestId("unmeasurable-measure_revenue")).toBeNull();
  });

  it("a reader who is not the owner or a Team reader reaches every tool (Advanced, Set alert, Guide, Decision Bot) but never the SQL", () => {
    reader.ops = false;
    try {
      render(
        <InsightsDashboard
          list={{ scope: "everyone", saving: true, items: [measureItem], measures: [] } as unknown as InsightList}
          onChanged={vi.fn()}
          feed={{ measure_revenue: { result: sampleResult } }}
          streaming={false}
        />,
      );
      expect(screen.getByTestId("tab-advanced")).toBeTruthy();
      expect(screen.getByTestId("new-trigger-btn")).toHaveTextContent("Set alert");
      expect(screen.getByTestId("genie-one-guide-btn")).toBeTruthy();
      expect(screen.getByTestId("genie-one-decision-bot-btn")).toBeTruthy();
      fireEvent.click(screen.getByTestId("tab-all-views"));
      expect(screen.queryByTestId("tile-quick-sql-measure_revenue")).toBeNull();
      expect(screen.queryByTestId("sql-trigger-measure_revenue")).toBeNull();
      expect(screen.getByTestId("tile-quick-research-measure_revenue")).toHaveTextContent("Explain");
      expect(screen.getByTestId("insights-tab-help")).toHaveTextContent(/The charts you keep|Every chart the Workbench can draw/);
    } finally {
      reader.ops = true;
    }
  });

  it("a reader who is not the owner or a Team reader cannot reach Definitions or Accuracy checks, from the tab or from the Knowledge Store", async () => {
    reader.ops = false;
    try {
      render(
        <InsightsDashboard
          list={{ scope: "everyone", saving: true, items: [measureItem], measures: [] } as unknown as InsightList}
          onChanged={vi.fn()}
          feed={{ measure_revenue: { result: sampleResult } }}
          streaming={false}
        />,
      );
      fireEvent.click(screen.getByTestId("tab-advanced"));
      expect(screen.getByTestId("tab-monitors")).toBeTruthy();
      expect(screen.queryByTestId("tab-ontology")).toBeNull();
      expect(screen.queryByTestId("tab-benchmarks")).toBeNull();
      expect(screen.queryByTestId("ontology-tab-panel")).toBeNull();
      expect(screen.queryByTestId("benchmarks-workspace")).toBeNull();
      fireEvent.click(screen.getByTestId("tab-dashboard"));
      fireEvent.click(screen.getByTestId("genie-one-guide-btn"));
      await screen.findByTestId("genie-knowledge-drawer");
      expect(screen.queryByTestId("knowledge-open-ontology-btn")).toBeNull();
    } finally {
      reader.ops = true;
    }
  });

  it("shows Agent Mode workflow stages, Answer now early synthesis control, and forwards session instruction focus", async () => {
    const releaseRef: { fn: (() => void) | null } = { fn: null };
    askMock.mockImplementationOnce(
      (_req: unknown, signal?: AbortSignal) =>
        (async function* () {
          yield { event: "status", data: { step: "planning", message: "Planning multi-step queries" } };
          await new Promise<void>((resolve) => {
            releaseRef.fn = resolve;
            signal?.addEventListener("abort", () => resolve(), { once: true });
          });
        })(),
    );
    askMock.mockImplementationOnce(() =>
      (async function* () {
        yield {
          event: "answer",
          data: {
            answer_id: "a-now",
            question: "Summary",
            conversation_id: "c-now",
            outcome: "answered",
            latency_ms: 420,
            direct_answer: "Concise cited summary.",
            facts: [],
            not_found: [],
            hidden: { count: 0 },
            conflicts: [],
            freshness: { as_of: "2026-12-01T00:00:00Z" },
            cited: [],
          },
        };
      })(),
    );

    render(
      <InsightsAsk
        mode="agent"
        customInstruction="Always split CAD and USD ledgers"
        onPinned={vi.fn()}
        queuedPrompt={{ id: 1, text: "Why did revenue spike in November?", mode: "agent" }}
      />,
    );

    expect(screen.getByTestId("genie-agent-stages")).toHaveTextContent("Plan");
    expect(screen.getByTestId("genie-agent-stages")).toHaveTextContent("Multi-SQL");
    expect(screen.getByTestId("genie-agent-stages")).toHaveTextContent("Reflect");
    expect(screen.getByTestId("genie-agent-stages")).toHaveTextContent("Cited report");
    expect(screen.getByTestId("insights-ask-session-rule")).toHaveTextContent("Always split CAD and USD ledgers");

    // Verify Agent Mode sent deep=true, mode="deep", and focus=customInstruction
    await waitFor(() => expect(askMock).toHaveBeenCalledTimes(1));
    expect(askMock.mock.calls[0][0]).toEqual(
      expect.objectContaining({
        mode: "deep",
        deep: true,
        focus: "Always split CAD and USD ledgers",
      }),
    );

    // While busy in Agent Mode, "Answer now" button appears and steers to immediate fast synthesis
    const answerNowBtn = await screen.findByTestId("genie-agent-answer-now");
    fireEvent.click(answerNowBtn);

    await waitFor(() => expect(askMock).toHaveBeenCalledTimes(2));
    expect(askMock.mock.calls[1][0]).toEqual(
      expect.objectContaining({
        mode: "fast",
        deep: false,
      }),
    );
    releaseRef.fn?.();
  });
});
