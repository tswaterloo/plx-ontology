import { readFileSync } from "node:fs";
import { join } from "node:path";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AskEvent, InsightInfo, InsightList, InsightResult } from "@/lib/types";

const ask = vi.fn();
const saveInsight = vi.fn();
const getInsight = vi.fn();
const deleteInsight = vi.fn();
const setInsightSchedule = vi.fn();
const readInsightFiltered = vi.fn();
const proposeMeasureCandidate = vi.fn();
const getMemory = vi.fn();
const saveMemory = vi.fn();
const forgetMemory = vi.fn();
const createAssistWorkflow = vi.fn();
const createMeasureWatch = vi.fn();
const getMeasureCandidates = vi.fn();
const getAssistWorkflows = vi.fn();
const getObserved = vi.fn();
const getGaps = vi.fn();
const getFeedback = vi.fn();
const getAllFeedback = vi.fn();

// an owner/Team reader: the builder's tools (Definitions, New chart) are theirs
vi.mock("@/components/auth", () => ({
  useAuth: () => ({ state: { status: "signed-in", me: { principal: "p", ops_reader: true } }, refresh: () => undefined }),
}));
vi.mock("@/lib/api", () => ({
  ask: (...a: unknown[]) => ask(...a),
  saveInsight: (...a: unknown[]) => saveInsight(...a),
  getInsight: (...a: unknown[]) => getInsight(...a),
  deleteInsight: (...a: unknown[]) => deleteInsight(...a),
  setInsightSchedule: (...a: unknown[]) => setInsightSchedule(...a),
  readInsightFiltered: (...a: unknown[]) => readInsightFiltered(...a),
  proposeMeasureCandidate: (...a: unknown[]) => proposeMeasureCandidate(...a),
  getMemory: (...a: unknown[]) => getMemory(...a),
  saveMemory: (...a: unknown[]) => saveMemory(...a),
  forgetMemory: (...a: unknown[]) => forgetMemory(...a),
  createAssistWorkflow: (...a: unknown[]) => createAssistWorkflow(...a),
  createMeasureWatch: (...a: unknown[]) => createMeasureWatch(...a),
  getMeasureCandidates: (...a: unknown[]) => getMeasureCandidates(...a),
  getAssistWorkflows: (...a: unknown[]) => getAssistWorkflows(...a),
  getObserved: (...a: unknown[]) => getObserved(...a),
  getGaps: (...a: unknown[]) => getGaps(...a),
  getFeedback: (...a: unknown[]) => getFeedback(...a),
  getAllFeedback: (...a: unknown[]) => getAllFeedback(...a),
  sendNoteFeedback: vi.fn().mockResolvedValue({ ok: true }),
  getInsightNews: () => Promise.resolve({ items: [] }),
  putAwayInsightNews: () => Promise.resolve(),
}));

import { ChartView, type AskChart } from "@/components/charts/chart-view";
import { INK } from "@/components/charts/scale";
import { CreateInsightModal } from "./create-insight-modal";
import { CreateTriggerModal } from "./create-trigger-modal";
import { InsightsDashboard } from "./dashboard";
import { GenieSpaceDrawer } from "./genie-space-drawer";
import { OntologyAndMeasuresPanel } from "./ontology-map";
import { WidgetLibraryDrawer } from "./widget-library-drawer";

const baseItem: InsightInfo = {
  id: "po_open",
  title: "Open PO spend",
  about: "Open purchase orders by supplier.",
  group: "Purchasing",
  saved: false,
  question: null,
  schedule: "",
  notify: "never",
  chart: { kind: "bar", x: "supplier", y: ["amount"] },
  measure: {
    id: "open_po_spend",
    name: "Open PO spend",
    owner: "Purchasing",
    version: "1",
    definition: "Sum of open PO value by supplier.",
  },
};

function makeResult(item: InsightInfo): InsightResult {
  return {
    ...item,
    sql: "SELECT supplier, amount FROM biz.purchase_orders",
    columns: ["supplier", "amount"],
    rows: [["Maple Leaf Soapworks Manufacturing Ltd.", "42000"]],
    people: [],
    row_count: 1,
    truncated: false,
    as_of: null,
    read_at: "2026-11-28T12:00:00Z",
    drawn: {
      kind: "bar",
      title: item.title,
      x: "supplier",
      labels: ["Maple Leaf Soapworks Manufacturing Ltd."],
      series: [{ name: "amount", values: [42000] }],
      as_of: null,
      sql: "SELECT supplier, amount FROM biz.purchase_orders",
    },
  };
}

const sampleList: InsightList = {
  scope: "everyone",
  saving: true,
  items: [baseItem],
  measures: [
    {
      id: "open_po_spend",
      name: "Open PO spend",
      owner: "Purchasing",
      unit: "CAD",
      source: "purchase_orders",
      period: "Current open POs",
      definition: "Sum of open PO value by supplier.",
      dimensions: ["supplier", "month"],
      ask: "Open PO spend by supplier",
      sql: "SELECT supplier, SUM(amount) AS value FROM biz.purchase_orders GROUP BY 1",
    },
  ],
};

function makeAskStream(events: AskEvent[]): AsyncGenerator<AskEvent> {
  return (async function* () {
    for (const ev of events) yield ev;
  })();
}

beforeEach(() => {
  window.localStorage.clear();
  document.documentElement.classList.remove("dark");
  ask.mockReset();
  saveInsight.mockReset().mockResolvedValue({
    id: "custom_po_spend",
    title: "Open PO spend by supplier",
    about: "Generated custom insight",
    group: "Pinned by you",
    saved: true,
    question: "Open PO spend by supplier",
    schedule: "",
    notify: "never",
    chart: { kind: "bar", x: "supplier", y: ["amount"] },
  });
  getInsight.mockReset().mockImplementation((id: string) => {
    const found = sampleList.items.find((i) => i.id === id) ?? {
      ...baseItem,
      id,
      title: "Open PO spend by supplier",
      saved: true,
    };
    return Promise.resolve(makeResult(found));
  });
  deleteInsight.mockReset().mockResolvedValue(undefined);
  setInsightSchedule.mockReset().mockResolvedValue({});
  readInsightFiltered.mockReset();
  proposeMeasureCandidate.mockReset().mockResolvedValue({ id: "mc-1", status: "pending" });
  getMemory.mockReset().mockResolvedValue({ available: true, items: [] });
  saveMemory.mockReset().mockResolvedValue({ id: 1, kind: "instruction", text: "Rule" });
  forgetMemory.mockReset().mockResolvedValue(undefined);
  createAssistWorkflow.mockReset().mockResolvedValue({ workflow_id: "wf-1" });
  createMeasureWatch.mockReset().mockResolvedValue({ id: "w-1", title: "Watch" });
  getMeasureCandidates.mockReset().mockResolvedValue({ candidates: [], counts: { pending: 0, approved: 0, dismissed: 0 }, total: 0, can_review: true });
  getAssistWorkflows.mockReset().mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] });
  getObserved.mockReset().mockResolvedValue({ available: true, days: [], failures: [] });
  getGaps.mockReset().mockResolvedValue({ on: true, gaps: [] });
  getFeedback.mockReset().mockResolvedValue({ entries: [], all_readers: false });
  getAllFeedback.mockReset().mockResolvedValue({ entries: [], all_readers: false });
});

afterEach(() => {
  cleanup();
  document.documentElement.classList.remove("dark");
});

describe("R6 portals, custom insight creation, dark tokens, and chart labels", () => {
  it("portals CreateInsightModal to document.body, opens from New insight, and creates a custom insight cleanly", async () => {
    ask.mockImplementation(() =>
      makeAskStream([
        { event: "status", data: { step: "sql", detail: "Running query..." } as never },
        {
          event: "charts",
          data: {
            charts: [
              {
                kind: "bar",
                title: "Open PO spend by supplier",
                x: "supplier",
                labels: ["Maple Leaf Soapworks Manufacturing Ltd."],
                series: [{ name: "amount", values: [42000] }],
                sql: "SELECT supplier, SUM(amount) AS amount FROM biz.purchase_orders GROUP BY 1",
              },
            ],
          } as never,
        },
        {
          event: "answer",
          data: {
            direct_answer: "Here is open PO spend by supplier.",
            charts: [],
            cited: [],
          } as never,
        },
      ]),
    );

    const onChanged = vi.fn();
    const { container } = render(
      <div data-testid="transformed-ancestor" style={{ transform: "translate3d(0, 0, 0)" }}>
        <InsightsDashboard
          list={sampleList}
          onChanged={onChanged}
          feed={{ po_open: { result: makeResult(baseItem) } }}
          streaming={false}
        />
      </div>,
    );

    // New chart is a builder's tool, under Definitions
    fireEvent.click(screen.getByTestId("tab-definitions"));
    fireEvent.click(screen.getByTestId("new-chart-link"));

    const modal = await screen.findByTestId("create-insight-modal");
    expect(modal).toBeInTheDocument();
    // Portaled into document.body (outside transformed ancestor) with data-dir="w" wrapper
    expect(container.contains(modal)).toBe(false);
    expect(document.body.contains(modal)).toBe(true);
    expect(modal.closest("[data-dir='w']")).toBeTruthy();

    // Type a plain-English custom prompt (no manual SQL required!) and submit
    fireEvent.change(screen.getByTestId("create-insight-custom-prompt"), {
      target: { value: "Open PO spend by supplier" },
    });
    expect(screen.getByTestId("create-insight-ask-handoff").getAttribute("href")).toContain("/ask?q=");
    fireEvent.click(screen.getByTestId("create-insight-submit"));

    await waitFor(() => expect(saveInsight).toHaveBeenCalledTimes(1));
    expect(saveInsight).toHaveBeenCalledWith(
      expect.objectContaining({
        title: "Open PO spend by supplier",
        question: "Open PO spend by supplier",
        sql: "SELECT supplier, SUM(amount) AS amount FROM biz.purchase_orders GROUP BY 1",
      }),
    );
    expect(onChanged).toHaveBeenCalledTimes(1);

    // Modal closes and new custom tile renders optimistically on the dashboard
    await waitFor(() => expect(screen.queryByTestId("create-insight-modal")).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByTestId("insight-custom_po_spend")).toBeInTheDocument());
  });

  it("resets stale state when CreateInsightModal closes and reopens", () => {
    const onClose = vi.fn();
    const { rerender } = render(
      <CreateInsightModal
        open
        onClose={onClose}
        items={[baseItem]}
        measures={sampleList.measures}
        onAddTile={vi.fn()}
        initialMode="custom"
      />,
    );

    const promptInput = screen.getByTestId("create-insight-custom-prompt") as HTMLTextAreaElement;
    fireEvent.change(promptInput, { target: { value: "Temporary draft prompt" } });
    expect(promptInput.value).toBe("Temporary draft prompt");

    rerender(
      <CreateInsightModal
        open={false}
        onClose={onClose}
        items={[baseItem]}
        measures={sampleList.measures}
        onAddTile={vi.fn()}
        initialMode="custom"
      />,
    );
    rerender(
      <CreateInsightModal
        open
        onClose={onClose}
        items={[baseItem]}
        measures={sampleList.measures}
        onAddTile={vi.fn()}
        initialMode="custom"
      />,
    );

    expect((screen.getByTestId("create-insight-custom-prompt") as HTMLTextAreaElement).value).toBe("");
  });

  it("portals CreateTriggerModal, GenieSpaceDrawer, and WidgetLibraryDrawer directly to document.body", async () => {
    const { container } = render(
      <div data-testid="glass-ancestor" style={{ backdropFilter: "blur(20px)" }}>
        <CreateTriggerModal open onClose={vi.fn()} measures={sampleList.measures} />
        <GenieSpaceDrawer
          open
          onClose={vi.fn()}
          list={sampleList}
          onRunQuestion={vi.fn()}
          onJumpToTile={vi.fn()}
        />
        <WidgetLibraryDrawer
          open
          onClose={vi.fn()}
          allItems={[baseItem]}
          canvasIdSet={new Set(["po_open"])}
          onToggleCanvas={vi.fn()}
          onResetCurated={vi.fn()}
        />
      </div>,
    );

    const triggerModal = await screen.findByTestId("create-trigger-modal");
    const genieDrawer = await screen.findByTestId("genie-space-drawer");
    const widgetDrawer = await screen.findByTestId("widget-library-drawer");

    for (const overlay of [triggerModal, genieDrawer, widgetDrawer]) {
      expect(container.contains(overlay)).toBe(false);
      expect(document.body.contains(overlay)).toBe(true);
      expect(overlay.closest("[data-dir='w']")).toBeTruthy();
    }
  });

  it("uses semantic surface tokens without hardcoded dark:bg-[#...] black boxes and defaults ThemeProvider to light", () => {
    const { container } = render(
      <OntologyAndMeasuresPanel
        measures={sampleList.measures ?? []}
        items={[baseItem]}
        canvasIdSet={new Set(["po_open"])}
        onToggleCanvas={vi.fn()}
        onJumpToTile={vi.fn()}
      />,
    );

    // Pin to Home gives visible confirmation
    const pinHomeBtn = screen.getByTestId("measure-pin-home-open_po_spend");
    fireEvent.click(pinHomeBtn);
    expect(pinHomeBtn).toHaveTextContent("Pinned to Home");

    // Rendered DOM and source components contain zero dark:bg-[#...] hex overrides
    expect(container.innerHTML).not.toMatch(/dark:bg-\[#/);

    const filesToCheck = [
      "src/components/insights/ontology-map.tsx",
      "src/components/insights/benchmarks-panel.tsx",
      "src/components/insights/dashboard.tsx",
      "src/components/insights/create-insight-modal.tsx",
      "src/components/insights/create-trigger-modal.tsx",
      "src/components/insights/genie-space-drawer.tsx",
      "src/components/insights/genie-knowledge-drawer.tsx",
      "src/components/insights/genie-one-bar.tsx",
      "src/components/insights/glass-box-inspector.tsx",
      "src/components/autopilot/assist-workflows.tsx",
      "src/components/autopilot/suggestions-tab.tsx",
      "src/components/artifacts/artifacts-studio.tsx",
    ];
    for (const rel of filesToCheck) {
      const src = readFileSync(join(process.cwd(), rel), "utf8");
      expect(src, `${rel} must not contain dark:bg-[#...] overrides`).not.toMatch(/dark:bg-\[#/);
    }

    const themeSrc = readFileSync(join(process.cwd(), "src/components/theme.tsx"), "utf8");
    expect(themeSrc).toContain('forcedTheme="light"');
    expect(themeSrc).toContain('defaultTheme="light"');
    expect(themeSrc).toContain("enableSystem={false}");

    const wCss = readFileSync(join(process.cwd(), "src/app/(w)/w.css"), "utf8");
    expect(wCss).not.toContain(':root.dark [data-dir="w"]');
    expect(wCss).not.toContain(":root.dark[data-shell]");
  });

  it("renders high-contrast non-empty visible axis labels across bar, horizontal_bar, line, and pie charts without clipping", () => {
    const longNames = [
      "Maple Leaf Soapworks Manufacturing Ltd.",
      "Pacific Northwest Packaging Supply Co.",
      "Northern Timber & Paper Converters",
      "Great Lakes Industrial Polymers Inc.",
    ];

    const charts: AskChart[] = [
      {
        kind: "bar",
        title: "Supplier spend bar",
        x: "supplier",
        labels: longNames,
        series: [{ name: "spend", values: [120000, 95000, 74000, 51000] }],
      },
      {
        kind: "bar",
        title: "Supplier spend horizontal",
        x: "supplier",
        labels: longNames,
        series: [{ name: "spend", values: [120000, 95000, 74000, 51000] }],
        spec: { kind: "bar", x: "supplier", y: ["spend"], horizontal: true },
      },
      {
        kind: "line",
        title: "Supplier spend line",
        x: "supplier",
        labels: longNames,
        series: [{ name: "spend", values: [120000, 95000, 74000, 51000] }],
      },
      {
        kind: "pie",
        title: "Supplier share pie",
        x: "supplier",
        labels: longNames,
        series: [{ name: "spend", values: [120000, 95000, 74000, 51000] }],
      },
    ];

    for (const chart of charts) {
      const { unmount } = render(<ChartView chart={chart} />);
      const svg = screen.getByRole("img", { name: chart.title });
      const texts = Array.from(svg.querySelectorAll("text"));
      expect(texts.length).toBeGreaterThan(0);

      // Every label must use readable light ink (never dark-mode white text on light surface)
      const lightInkValues = new Set([INK.light.text, INK.light.muted]);
      for (const el of texts) {
        const fill = el.getAttribute("fill");
        if (fill && fill.startsWith("#") && fill.toLowerCase() !== "#ffffff") {
          expect(
            lightInkValues.has(fill) || fill === "#141413",
            `${chart.title} label "${el.textContent}" rendered with unexpected fill ${fill}`,
          ).toBe(true);
        }
        const x = Number(el.getAttribute("x") ?? "0");
        const y = Number(el.getAttribute("y") ?? "0");
        expect(x).toBeGreaterThanOrEqual(0);
        expect(y).toBeGreaterThanOrEqual(0);
      }

      // First long supplier name must render visibly in the SVG text nodes
      const textBlob = texts.map((t) => t.textContent ?? "").join(" | ");
      expect(textBlob).toContain("Maple Leaf Soapworks");
      expect(textBlob).toContain("Pacific Northwest");
      unmount();
    }
  });
});
