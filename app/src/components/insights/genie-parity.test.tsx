import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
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

  it("opened for a forecast (the card's menu) it reads at once and shows a result, never an empty box (12-02 walk)", async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: false, status: 503, json: async () => ({}) });
    vi.stubGlobal("fetch", fetchMock);
    try {
      render(<DeepResearchPanel item={measureItem} data={sampleResult} initialMode="forecast" />);
      await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));
      expect(JSON.parse(fetchMock.mock.calls[0][1].body).params.arguments).toEqual({ id: "revenue", forecast: 3 });
      // the server's read failed here: the chart's own points answer, and it says so
      const box = await screen.findByTestId("deep-forecast-measure_revenue");
      await waitFor(() => expect(box.textContent?.trim().length ?? 0).toBeGreaterThan(20));
    } finally {
      vi.unstubAllGlobals();
    }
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

    // the Knowledge Store is the builder's, under Definitions, not beside the question box
    expect(screen.queryByTestId("genie-one-guide-btn")).toBeNull();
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

describe("A kept table reads at a glance", () => {
  it("sizes each column by its longest cell and says which question the kept chart counts", () => {
    // 12-15 walk: "262 days late" wrapped over three lines beside a long supplier name, and a
    // 7-row "Late POs" sat beside an Ask answer of 42 without saying what it counts
    const kept: InsightInfo = {
      id: "s7", title: "Late POs", about: "Which purchase orders are really late right now?", group: "Purchasing",
      saved: true, question: "Which purchase orders are really late right now?", schedule: "", notify: "never", chart: null,
    };
    const result: InsightResult = {
      ...kept, sql: "SELECT 1", columns: ["po_number", "supplier_line", "late", "note"],
      rows: [["PO4837", "Ningbo Passen Packaging Products Co. Ltd", "262 days late", "Ocean Breeze bottles and caps short of the order"],
        ["106001", "DSM · BC pilot", "168 days late", "Beta-carotene line not received"]],
      people: [null, null], row_count: 2, truncated: false, as_of: "2026-12-15", read_at: "2026-12-15T18:00:00Z", drawn: null,
    } as unknown as InsightResult;
    render(<InsightsDashboard list={{ scope: "everyone", saving: true, items: [kept] }} onChanged={vi.fn()} feed={{ s7: { result } }} streaming={false} />);
    fireEvent.click(screen.getByTestId("tab-all-views"));
    expect(screen.getByTestId("tile-question-s7")).toHaveTextContent("Kept from your question: Which purchase orders are really late right now?");
    const first = screen.getByTestId("tile-table-s7").querySelector("tbody tr")!.querySelectorAll("td");
    expect(first[0].getAttribute("data-fit")).toBe("whitespace-nowrap");     // PO4837
    expect(first[2].getAttribute("data-fit")).toBe("whitespace-nowrap");     // 262 days late
    expect(first[1].getAttribute("data-fit")).toContain("whitespace-normal"); // a long supplier name wraps
  });
});

describe("Genie One UX Unification: 3-Mode Flash | Chat | Agent Mode, Knowledge Store & 1-Click Tile Actions", () => {
  it("one question box with one Deep switch (plain ask by default), no filler line, sample questions, and builder tools under Definitions", async () => {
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

    // the Ask API keeps its three modes; the page sends the plain ask or Deep
    expect(askRequestExtraForGenieMode("flash")).toEqual({ mode: "fast", deep: false });
    expect(askRequestExtraForGenieMode("chat")).toEqual({ mode: "auto", deep: false });
    expect(askRequestExtraForGenieMode("agent")).toEqual({ mode: "deep", deep: true });
    // a stored "flash" from the old three-way switch reads as the plain ask
    window.localStorage.setItem(GENIE_MODE_STORAGE_KEY, "flash");
    expect(loadGenieMode()).toBe("chat");
    window.localStorage.removeItem(GENIE_MODE_STORAGE_KEY);

    render(
      <InsightsDashboard
        list={list}
        onChanged={vi.fn()}
        feed={{ measure_revenue: { result: sampleResult } }}
        streaming={false}
      />,
    );

    const strip = screen.getByTestId("genie-one-command-strip");
    expect(within(strip).getAllByRole("textbox")).toHaveLength(1);
    expect(screen.queryByTestId("genie-mode-selector")).toBeNull();
    expect(screen.queryByTestId("genie-one-decision-bot-btn")).toBeNull();
    const deep = screen.getByTestId("genie-deep-switch");
    expect(deep).toHaveAttribute("aria-checked", "false");
    expect(deep.getAttribute("title")).toContain("several steps");
    expect(screen.getByTestId("genie-one-submit")).toHaveTextContent("Ask");
    expect(screen.queryByTestId("genie-mode-hint")).toBeNull();   // 12-05 owner: no filler line under the plain box
    // owner 12-09: no fixed sample questions; the chips are only the person's own recent ones
    expect(await screen.findByTestId("genie-one-chips-unread")).toBeTruthy();
    expect(screen.queryByText("What were our sales last month?")).toBeNull();

    // Deep on: persists, says what it does, and offers why questions (the Decision Bot's folded in)
    fireEvent.click(deep);
    expect(screen.getByTestId("genie-deep-switch")).toHaveAttribute("aria-checked", "true");
    expect(window.localStorage.getItem(GENIE_MODE_STORAGE_KEY)).toBe("agent");
    expect(screen.getByTestId("genie-mode-hint")).toHaveTextContent("It takes a few minutes");
    expect(screen.queryByText("What drove the change in revenue and gross margin last month?")).toBeNull();
    fireEvent.click(screen.getByTestId("genie-deep-switch"));
    expect(window.localStorage.getItem(GENIE_MODE_STORAGE_KEY)).toBe("chat");

    // the card: How it's calculated and Why did it change?, no SQL button on the face
    expect(screen.getByTestId("tile-chip-why-measure_revenue")).toHaveTextContent("Why did it change?");
    expect(screen.queryByTestId("tile-quick-sql-measure_revenue")).toBeNull();

    // the Knowledge Store opens from Definitions and wires Inspect -> How it's calculated
    fireEvent.click(screen.getByTestId("tab-definitions"));
    fireEvent.click(screen.getByTestId("genie-one-guide-btn"));
    expect(await screen.findByTestId("genie-knowledge-drawer")).toBeTruthy();
    fireEvent.click(screen.getByTestId("knowledge-tab-assets"));
    fireEvent.click(screen.getByTestId("knowledge-inspect-tile-measure_revenue"));
    expect(await screen.findByTestId("glass-box-inspector-measure_revenue")).toBeTruthy();

    fireEvent.click(screen.getByTestId("tab-definitions"));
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

  it("a reader who is not the owner or a Team reader asks, sets alerts and explains every card, but never sees Definitions or the SQL", () => {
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
      expect(screen.getByTestId("genie-one-input")).toBeTruthy();
      expect(screen.queryByTestId("tab-definitions")).toBeNull();
      expect(screen.queryByTestId("genie-one-guide-btn")).toBeNull();
      fireEvent.click(screen.getByTestId("tab-all-views"));
      expect(screen.queryByTestId("tile-quick-sql-measure_revenue")).toBeNull();
      expect(screen.queryByTestId("sql-trigger-measure_revenue")).toBeNull();
      expect(screen.getByTestId("tile-chip-why-measure_revenue")).toHaveTextContent("Why did it change?");
      fireEvent.click(screen.getByTestId("tile-how-calc-measure_revenue"));
      expect(screen.queryByTestId("glass-box-sql-measure_revenue")).toBeNull();
      expect(screen.getByTestId("insights-tab-help")).toHaveTextContent(/The charts you keep|Every chart the Workbench can draw/);
      fireEvent.click(screen.getByTestId("tab-alerts"));
      expect(screen.getByTestId("insights-tab-help")).toHaveTextContent("Add one with New trigger");
      expect(screen.queryByTestId("ontology-tab-panel")).toBeNull();
      expect(screen.queryByTestId("benchmarks-workspace")).toBeNull();
    } finally {
      reader.ops = true;
    }
  });

  it("Deep says it is working, offers Answer now and Stop, and forwards the Knowledge Store instruction", async () => {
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

    expect(screen.getByTestId("insights-ask-session-rule")).toHaveTextContent(/Answers follow your instruction:\s*Always split CAD and USD ledgers/);
    // no second question box inside the answers
    expect(screen.queryByRole("textbox")).toBeNull();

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
    expect(await screen.findByTestId("genie-agent-banner")).toHaveTextContent("Deep is working through the question in steps.");
    expect(screen.getByTestId("insights-ask-stop")).toHaveTextContent("Stop");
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
