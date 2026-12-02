import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { InsightInfo, InsightList } from "@/lib/types";

const getMemory = vi.fn();
const saveMemory = vi.fn();
const forgetMemory = vi.fn();

vi.mock("@/lib/api", () => ({
  getMemory: (...a: unknown[]) => getMemory(...a),
  saveMemory: (...a: unknown[]) => saveMemory(...a),
  forgetMemory: (...a: unknown[]) => forgetMemory(...a),
}));

import {
  BUILT_IN_DOMAIN_RULES,
  GENIE_SESSION_INSTRUCTION_KEY,
  GenieKnowledgeDrawer,
  loadSessionInstruction,
  saveSessionInstruction,
  summarizeBenchmarkHealth,
} from "./genie-knowledge-drawer";

const verifiedTile: InsightInfo = {
  id: "measure_revenue",
  title: "Monthly revenue invoiced",
  about: "Net line revenue on posted sales invoices.",
  group: "Measures: Finance",
  saved: false,
  question: "Show monthly revenue invoiced",
  schedule: "",
  notify: "never",
  chart: { kind: "line", x: "month", y: ["value"] },
  measure: {
    id: "revenue",
    name: "Monthly revenue invoiced",
    definition: "Sum of posted BC sales invoice net lines.",
    owner: "Finance",
    version: "v3",
    defined_on: "2026-11-20",
  },
};

const adhocTile: InsightInfo = {
  id: "late_pos_adhoc",
  title: "Late POs by supplier",
  about: "Ad-hoc late purchase orders table.",
  group: "Purchasing",
  saved: true,
  question: "Which suppliers have late POs?",
  schedule: "",
  notify: "never",
  chart: { kind: "bar", x: "supplier", y: ["late_count"] },
  measure: null,
};

const sampleList: InsightList = {
  scope: "everyone",
  saving: true,
  items: [verifiedTile, adhocTile],
  measures: [
    {
      id: "revenue",
      name: "Monthly revenue invoiced",
      definition: "Sum of posted BC sales invoice net lines.",
      owner: "Finance",
      version: "v3",
      unit: "money",
      source: "biz.bc_sales_invoices",
      dimensions: ["customer", "month"],
      period: "last 12 months",
      ask: "Show monthly revenue invoiced by currency",
      checked: { status: "trusted", why: "Every figure matched the database last night." },
    },
    {
      id: "late_pos",
      name: "Late purchase orders",
      definition: "Open POs past promised delivery date excluding cancelled orders.",
      owner: "Purchasing",
      version: "v1",
      unit: "count",
      source: "biz.purchase_orders",
      dimensions: ["supplier", "month"],
      period: "current open POs",
      ask: "Which suppliers have late purchase orders?",
    },
  ],
};

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  getMemory.mockReset().mockResolvedValue({
    available: true,
    items: [{ id: 101, kind: "instruction", text: "Exclude intercompany transfers.", at: "2026-11-25T00:00:00Z" }],
  });
  saveMemory.mockReset().mockImplementation(async (body: { text: string }) => ({
    id: 102,
    kind: "instruction",
    text: body.text,
    at: "2026-12-01T00:00:00Z",
  }));
  forgetMemory.mockReset().mockResolvedValue(undefined);
});

afterEach(() => {
  cleanup();
});

describe("GenieKnowledgeDrawer (4-pillar Databricks Genie Knowledge Store & Benchmarks)", () => {
  it("portals cleanly to document.body and exposes all 4 Knowledge Store pillars", async () => {
    const onRunQuestion = vi.fn();
    const onJumpToTile = vi.fn();
    const onInspectTile = vi.fn();
    const onOpenOntology = vi.fn();
    const onOpenBenchmarks = vi.fn();
    const onClose = vi.fn();

    const { container } = render(
      <div style={{ transform: "translate3d(0, 0, 0)" }}>
        <GenieKnowledgeDrawer
          open
          advanced
          onClose={onClose}
          list={sampleList}
          canvasItems={[verifiedTile, adhocTile]}
          onRunQuestion={onRunQuestion}
          onJumpToTile={onJumpToTile}
          onInspectTile={onInspectTile}
          onOpenOntology={onOpenOntology}
          onOpenBenchmarks={onOpenBenchmarks}
        />
      </div>,
    );

    const drawer = await screen.findByTestId("genie-knowledge-drawer");
    expect(container.contains(drawer)).toBe(false);
    expect(document.body.contains(drawer)).toBe(true);
    expect(drawer.closest("[data-dir='w']")).toBeTruthy();

    // Summary counters reflect real data
    expect(screen.getByTestId("knowledge-count-measures")).toHaveTextContent("2");
    expect(screen.getByTestId("knowledge-count-verified-assets")).toHaveTextContent("1/2");

    // Pillar 1: Metric Views & Governed Measures + Search + Measures & Lineage link
    expect(screen.getByTestId("knowledge-pane-measures")).toHaveTextContent("Monthly revenue invoiced");
    expect(screen.getByTestId("knowledge-pane-measures")).toHaveTextContent("Late purchase orders");

    fireEvent.change(screen.getByTestId("knowledge-measures-search"), { target: { value: "Purchasing" } });
    expect(screen.getByTestId("knowledge-pane-measures")).toHaveTextContent("Late purchase orders");
    expect(screen.getByTestId("knowledge-pane-measures")).not.toHaveTextContent("Monthly revenue invoiced");

    fireEvent.click(screen.getByTestId("knowledge-open-ontology-btn"));
    expect(onOpenOntology).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalled();
  });

  it("Pillar 2 (Trusted Assets): distinguishes Trusted from Not yet checked (an agreed measure or a custom query), with the nightly result in the header, and wires 1-click Inspect", async () => {
    const onInspectTile = vi.fn();
    const onClose = vi.fn();

    render(
      <GenieKnowledgeDrawer
        open
        advanced
        onClose={onClose}
        list={sampleList}
        canvasItems={[verifiedTile, adhocTile]}
        onRunQuestion={vi.fn()}
        onJumpToTile={vi.fn()}
        onInspectTile={onInspectTile}
        onOpenOntology={vi.fn()}
        onOpenBenchmarks={vi.fn()}
      />,
    );

    fireEvent.click(await screen.findByTestId("knowledge-tab-assets"));
    const pane = screen.getByTestId("knowledge-pane-assets");
    expect(pane).toHaveTextContent("Trusted ·");
    expect(pane).toHaveTextContent("1 trusted · 0 not yet checked · 1 custom query");
    expect(screen.getByTestId("knowledge-asset-row-late_pos_adhoc")).toHaveTextContent("Not yet checked");
    // the header's nightly figure is the server's check result per measure, not this browser's clicks
    const matched = sampleList.measures!.filter((m) => m.checked?.status === "trusted").length;
    expect(screen.getByTestId("knowledge-count-eval")).toHaveTextContent(`${matched}/${sampleList.measures!.length}`);

    // Filter to Verified only
    fireEvent.click(screen.getByTestId("knowledge-assets-filter-verified"));
    expect(screen.getByTestId("knowledge-asset-row-measure_revenue")).toBeTruthy();
    expect(screen.queryByTestId("knowledge-asset-row-late_pos_adhoc")).toBeNull();

    // Filter to Ad-hoc only
    fireEvent.click(screen.getByTestId("knowledge-assets-filter-adhoc"));
    expect(screen.getByTestId("knowledge-asset-row-late_pos_adhoc")).toBeTruthy();
    expect(screen.queryByTestId("knowledge-asset-row-measure_revenue")).toBeNull();

    // 1-click Inspect jumps to tile and closes drawer
    fireEvent.click(screen.getByTestId("knowledge-inspect-tile-late_pos_adhoc"));
    expect(onInspectTile).toHaveBeenCalledWith("late_pos_adhoc");
    expect(onClose).toHaveBeenCalled();
  });

  it("Pillar 3 (Agent Instructions & Domain Rules): shows built-in ERP/currency rules, saves session instruction & workspace rule", async () => {
    const onSessionInstructionChange = vi.fn();

    render(
      <GenieKnowledgeDrawer
        open
        advanced
        onClose={vi.fn()}
        list={sampleList}
        canvasItems={[verifiedTile]}
        onRunQuestion={vi.fn()}
        onJumpToTile={vi.fn()}
        onInspectTile={vi.fn()}
        onOpenOntology={vi.fn()}
        onOpenBenchmarks={vi.fn()}
        sessionInstruction=""
        onSessionInstructionChange={onSessionInstructionChange}
      />,
    );

    fireEvent.click(await screen.findByTestId("knowledge-tab-instructions"));

    // Active built-in ERP / currency / exclusion rules visible
    const builtInList = screen.getByTestId("knowledge-builtin-rules");
    expect(BUILT_IN_DOMAIN_RULES.length).toBeGreaterThanOrEqual(4);
    expect(builtInList).toHaveTextContent("Dual CAD and USD reporting");
    expect(builtInList).toHaveTextContent("Business Central and Sage functional basis");

    // Local session custom instruction persists to sessionStorage & notifies parent
    fireEvent.change(screen.getByTestId("knowledge-session-instruction-input"), {
      target: { value: "Show CAD first and break out freight separately" },
    });
    fireEvent.click(screen.getByTestId("knowledge-session-instruction-save"));
    expect(onSessionInstructionChange).toHaveBeenCalledWith("Show CAD first and break out freight separately");
    expect(loadSessionInstruction()).toBe("Show CAD first and break out freight separately");
    expect(window.sessionStorage.getItem(GENIE_SESSION_INSTRUCTION_KEY)).toBe(
      "Show CAD first and break out freight separately",
    );
    expect(screen.getByTestId("knowledge-session-instruction-status")).toHaveTextContent(
      "Appended to Genie queries for this session.",
    );

    // Clear session instruction
    fireEvent.click(screen.getByTestId("knowledge-session-instruction-clear"));
    expect(onSessionInstructionChange).toHaveBeenLastCalledWith("");
    expect(loadSessionInstruction()).toBe("");
    saveSessionInstruction("");

    // Workspace rule via memory API
    await waitFor(() => expect(screen.getByText("Exclude intercompany transfers.")).toBeTruthy());
    fireEvent.change(screen.getByTestId("knowledge-rule-input"), {
      target: { value: "Use posted invoice date for revenue recognition." },
    });
    fireEvent.click(screen.getByTestId("knowledge-rule-submit"));
    await waitFor(() =>
      expect(saveMemory).toHaveBeenCalledWith({
        kind: "instruction",
        text: "Use posted invoice date for revenue recognition.",
      }),
    );
  });

  it("Pillar 4 (Benchmarks & Eval Health): reports honest eval counts and navigates via Run benchmark check", async () => {
    // Initially 0 verdicts -> Not run
    const emptyHealth = summarizeBenchmarkHealth(sampleList);
    expect(emptyHealth.totalChecks).toBe(2);
    expect(emptyHealth.verifiedCount).toBe(0);
    expect(emptyHealth.passRatePct).toBeNull();

    // Seed real stored verdicts
    window.localStorage.setItem(
      "plx.insights.benchmarks.v2",
      JSON.stringify({
        custom: [],
        runs: {},
        verdicts: {
          measure_check_revenue: { status: "verified", at: "2026-12-01T14:00:00Z" },
          measure_check_late_pos: { status: "flagged", at: "2026-12-01T15:00:00Z" },
        },
      }),
    );
    const seededHealth = summarizeBenchmarkHealth(sampleList);
    expect(seededHealth.verifiedCount).toBe(1);
    expect(seededHealth.flaggedCount).toBe(1);
    expect(seededHealth.passRatePct).toBe(50);

    const onOpenBenchmarks = vi.fn();
    const onClose = vi.fn();
    render(
      <GenieKnowledgeDrawer
        open
        advanced
        onClose={onClose}
        list={sampleList}
        canvasItems={[verifiedTile, adhocTile]}
        onRunQuestion={vi.fn()}
        onJumpToTile={vi.fn()}
        onInspectTile={vi.fn()}
        onOpenOntology={vi.fn()}
        onOpenBenchmarks={onOpenBenchmarks}
      />,
    );

    fireEvent.click(await screen.findByTestId("knowledge-tab-benchmarks"));
    expect(screen.getByTestId("knowledge-bench-verified")).toHaveTextContent("1");
    expect(screen.getByTestId("knowledge-bench-flagged")).toHaveTextContent("1");
    expect(screen.getByTestId("knowledge-bench-passrate")).toHaveTextContent("50%");
    expect(screen.getByTestId("knowledge-bench-recent")).toHaveTextContent("Monthly revenue invoiced");
    expect(screen.getByTestId("knowledge-bench-recent")).toHaveTextContent("Late purchase orders");

    fireEvent.click(screen.getByTestId("knowledge-run-benchmark-btn"));
    expect(onOpenBenchmarks).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalled();
  });

  it("a reader who is not the owner or a Team reader sees no source tables, no builder buttons, and a measure only as Trusted when its nightly check matched", async () => {
    const unchecked: InsightList = {
      ...sampleList,
      measures: sampleList.measures!.map((m) => (m.id === "revenue" ? { ...m, checked: { status: "not_verified", why: "Its last check is out of date." } } : m)),
    };
    render(
      <GenieKnowledgeDrawer
        open
        onClose={vi.fn()}
        list={unchecked}
        canvasItems={[verifiedTile, adhocTile]}
        onRunQuestion={vi.fn()}
        onJumpToTile={vi.fn()}
        onInspectTile={vi.fn()}
        onOpenOntology={vi.fn()}
        onOpenBenchmarks={vi.fn()}
      />,
    );
    const measures = await screen.findByTestId("knowledge-pane-measures");
    expect(measures).not.toHaveTextContent("biz.");
    expect(screen.queryByTestId("knowledge-open-ontology-btn")).toBeNull();
    fireEvent.change(screen.getByTestId("knowledge-measures-search"), { target: { value: "purchase_orders" } });
    expect(screen.getByTestId("knowledge-pane-measures")).not.toHaveTextContent("Late purchase orders");
    fireEvent.click(screen.getByTestId("knowledge-tab-assets"));
    const pane = screen.getByTestId("knowledge-pane-assets");
    expect(pane).toHaveTextContent("Not yet checked");
    expect(pane).not.toHaveTextContent(/Trusted · |Verified SQL/);
    expect(screen.getByTestId("knowledge-count-verified-assets")).toHaveTextContent("0/2");
    fireEvent.click(screen.getByTestId("knowledge-tab-benchmarks"));
    expect(screen.queryByTestId("knowledge-run-benchmark-btn")).toBeNull();
  });
});
