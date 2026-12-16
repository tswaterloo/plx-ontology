import { beforeEach, describe, expect, it } from "vitest";
import type { InsightInfo, InsightResult } from "@/lib/types";
import {
  BENTO_STORAGE_KEY,
  MAX_STORED_CANVAS_TILES,
  applyBentoOrder,
  applyChartKindOverride,
  BENTO_SIZE_COLS,
  balanceCanvasSizes,
  clearBentoState,
  compatibleChartKinds,
  defaultTileSize,
  extractKpiSummary,
  formatResizeBadge,
  isInsightResultWithheld,
  loadBentoState,
  moveIdStep,
  nextBentoSize,
  normalizeInsightDomain,
  pickDefaultCanvasIds,
  reorderIds,
  roleCanvasIds,
  rowsToDrawnChart,
  saveBentoState,
  snapColsToBentoSize,
  snapHeightDeltaToBentoHeight,
} from "./bento-layout";

const baseInfo: InsightInfo = {
  id: "t1",
  title: "Tile 1",
  about: "About tile 1",
  group: "Finance",
  saved: false,
  question: null,
  schedule: "",
  notify: "never",
  chart: null,
};

const baseResult = (overrides: Partial<InsightResult> = {}): InsightResult => ({
  ...baseInfo,
  sql: "SELECT 1",
  columns: ["name", "value"],
  rows: [["A", "10"]],
  people: [],
  row_count: 1,
  truncated: false,
  as_of: null,
  read_at: "2026-11-25T10:00:00Z",
  drawn: null,
  ...overrides,
});

beforeEach(() => {
  window.localStorage.clear();
});

describe("bento-layout smart sizing", () => {
  it("sizes KPI charts and single-row summaries as compact 4-col (s)", () => {
    const kpiChart = {
      kind: "kpi" as const,
      title: "Monthly revenue",
      x: "month",
      labels: ["Oct", "Nov"],
      series: [{ name: "revenue", values: [100000, 125000] }],
      currency: "USD",
    };
    expect(defaultTileSize(baseInfo, baseResult({ drawn: kpiChart }))).toBe("s");
    expect(defaultTileSize(baseInfo, baseResult({ drawn: null, rows: [["120"]], columns: ["open_pos"], row_count: 1 }))).toBe("s");
  });

  it("sizes multi-panel charts and wide tables as full 12-col", () => {
    const multi = {
      kind: "bar" as const,
      title: "By currency",
      x: "customer",
      labels: [],
      series: [],
      panels: [
        { title: "CAD", labels: ["A"], series: [{ name: "v", values: [1] }] },
        { title: "USD", labels: ["B"], series: [{ name: "v", values: [2] }] },
      ],
    };
    expect(defaultTileSize(baseInfo, baseResult({ drawn: multi }))).toBe("full");
    expect(
      defaultTileSize(
        baseInfo,
        baseResult({
          drawn: null,
          columns: ["c1", "c2", "c3", "c4", "c5", "c6"],
          rows: [["1", "2", "3", "4", "5", "6"], ["7", "8", "9", "10", "11", "12"]],
          row_count: 2,
        }),
      ),
    ).toBe("full");
  });

  it("sizes time-series lines as balanced 6-col (or full when dense) and standard bars as medium 6-col", () => {
    const line6 = {
      kind: "line" as const,
      title: "Trend",
      x: "month",
      labels: ["Jan", "Feb", "Mar", "Apr", "May", "Jun"],
      series: [{ name: "rev", values: [1, 2, 3, 4, 5, 6] }],
    };
    expect(defaultTileSize(baseInfo, baseResult({ drawn: line6 }))).toBe("m");
    const line16 = {
      ...line6,
      labels: Array.from({ length: 16 }, (_, i) => `M${i + 1}`),
      series: [{ name: "rev", values: Array.from({ length: 16 }, (_, i) => i + 1) }],
    };
    expect(defaultTileSize(baseInfo, baseResult({ drawn: line16 }))).toBe("full");
    const bar = {
      kind: "bar" as const,
      title: "Suppliers",
      x: "supplier",
      labels: ["S1", "S2", "S3"],
      series: [{ name: "orders", values: [10, 8, 5] }],
    };
    expect(defaultTileSize(baseInfo, baseResult({ drawn: bar }))).toBe("m");
  });

  it("cycles sizes cleanly for one-click hover resize", () => {
    expect(nextBentoSize("s")).toBe("m");
    expect(nextBentoSize("m")).toBe("l");
    expect(nextBentoSize("l")).toBe("full");
    expect(nextBentoSize("full")).toBe("s");
  });
});

describe("extractKpiSummary", () => {
  it("extracts headline value, delta percent, and sparkline for KPI tiles", () => {
    const kpiChart = {
      kind: "kpi" as const,
      title: "Revenue",
      x: "month",
      labels: ["Sep", "Oct", "Nov"],
      series: [{ name: "revenue", values: [100, 200, 250] }],
      currency: "USD",
    };
    const summary = extractKpiSummary(baseInfo, baseResult({ drawn: kpiChart }));
    expect(summary).not.toBeNull();
    expect(summary?.kind).toBe("kpi");
    expect(summary?.rawValue).toBe(250);
    expect(summary?.deltaPct).toBeCloseTo(25, 2);
    expect(summary?.positive).toBe(true);
    expect(summary?.sparkline).toEqual([100, 200, 250]);
  });

  it("extracts single-row numeric summaries with paired currency column", () => {
    const summary = extractKpiSummary(
      baseInfo,
      baseResult({
        drawn: null,
        columns: ["amount_due", "amount_due_currency"],
        rows: [["45200.50", "CAD"]],
        row_count: 1,
      }),
    );
    expect(summary).not.toBeNull();
    expect(summary?.headline).toBe("45,200.5 CAD");
    expect(summary?.currency).toBe("CAD");
  });

  it("replaces raw lowercase 'value' label on Late sales orders and balances the 6 default executive tiles into 6-col rows", () => {
    const lateItem: InsightInfo = {
      ...baseInfo,
      id: "measure_late_orders",
      title: "Late sales orders",
      group: "Measures: Sales",
    };
    const summary = extractKpiSummary(
      lateItem,
      baseResult({ drawn: null, columns: ["value"], rows: [["58"]], row_count: 1 }),
    );
    expect(summary?.label).toBe("Open orders past promised date");
    expect(summary?.sparkline).toEqual([]);

    const defaultSix: InsightInfo[] = [
      "measure_revenue",
      "measure_gross_margin",
      "receivables_to_chase",
      "measure_orders_booked",
      "measure_late_orders",
      "supplier_lead_time",
    ].map((id) => ({ ...baseInfo, id, title: id }));
    const balanced = balanceCanvasSizes(defaultSix, {}, {});
    expect(Object.values(balanced)).toEqual(["m", "m", "m", "m", "m", "m"]);

    // 12-15 walk: a half-width table beside a 4-wide figure left a third of the row empty; the
    // table takes it; two figures share it; a size the person chose is kept
    const table = { ...baseInfo, id: "late", title: "Late POs", chart: { kind: "table" } } as unknown as InsightInfo;
    const kpi = { ...baseInfo, id: "rev", title: "Revenue", chart: { kind: "kpi" } } as unknown as InsightInfo;
    const line = { ...baseInfo, id: "trend", title: "Trend", chart: { kind: "line" } } as unknown as InsightInfo;
    const rows = { columns: ["po", "late"], rows: [["a", "1"], ["b", "2"]], row_count: 2, drawn: null } as unknown as InsightResult;
    expect(balanceCanvasSizes([table, kpi], { late: rows }, { late: "m" })).toEqual({ late: "m", rev: "m" });
    const packed = balanceCanvasSizes([table, kpi], { late: rows }, {});
    expect(Object.values(packed).reduce((n, sz) => n + BENTO_SIZE_COLS[sz], 0)).toBe(12);
    const two = balanceCanvasSizes([line, kpi], {}, {});
    expect(Object.values(two).reduce((n, sz) => n + BENTO_SIZE_COLS[sz], 0)).toBe(12);
    expect(normalizeInsightDomain("QA/QC")).toBe("Quality");
    expect(normalizeInsightDomain("Quality")).toBe("Quality");
  });
});

describe("order and persistence helpers", () => {
  it("reorders and moves ids without mutating input", () => {
    const ids = ["a", "b", "c", "d"];
    expect(reorderIds(ids, "a", "c")).toEqual(["b", "c", "a", "d"]);
    expect(moveIdStep(ids, "b", -1)).toEqual(["b", "a", "c", "d"]);
    expect(moveIdStep(ids, "a", -1)).toEqual(["a", "b", "c", "d"]);
    expect(ids).toEqual(["a", "b", "c", "d"]);
  });

  it("applies custom order while keeping unseen items at the end", () => {
    const items = [{ id: "a" }, { id: "b" }, { id: "c" }, { id: "d" }];
    expect(applyBentoOrder(items, ["c", "a"]).map((x) => x.id)).toEqual(["c", "a", "b", "d"]);
  });

  it("persists and clears Bento state in localStorage under plx.insights.bento.v1", () => {
    saveBentoState({ sizes: { t1: "full", t2: "s" }, order: ["t2", "t1"], hidden: ["t3"] });
    expect(window.localStorage.getItem(BENTO_STORAGE_KEY)).toBeTruthy();
    expect(loadBentoState()).toEqual({
      sizes: { t1: "full", t2: "s" },
      order: ["t2", "t1"],
      hidden: ["t3"],
    });
    clearBentoState();
    expect(loadBentoState()).toEqual({ sizes: {}, order: [], hidden: [] });
  });

  it("curates a balanced 6-tile default canvas for large libraries and snaps direct drag resizes cleanly", () => {
    const many = Array.from({ length: 14 }, (_, i) => ({
      ...baseInfo,
      id: `m${i + 1}`,
      group: ["Finance", "Sales", "Purchasing", "Operations", "Quality", "Customers"][i % 6],
      saved: i === 13,
    }));
    const curated = pickDefaultCanvasIds(many, 6);
    expect(curated).toHaveLength(6);
    expect(curated[0]).toBe("m14"); // pinned tile always kept first
    expect(snapColsToBentoSize(4.2)).toBe("s");
    expect(snapColsToBentoSize(6.5)).toBe("m");
    expect(snapColsToBentoSize(9)).toBe("l");
    expect(snapColsToBentoSize(11.4)).toBe("full");
    expect(snapHeightDeltaToBentoHeight("standard", 80)).toBe("tall");
    expect(snapHeightDeltaToBentoHeight("standard", -80)).toBe("compact");
    expect(formatResizeBadge("l", "tall")).toBe("Wide · Tall");
    expect(formatResizeBadge("m", "standard")).toBe("Half · Medium");
  });

  it("auto-trims bloated legacy canvasIds (> 16 tiles) back to the curated 6 default while preserving deliberate selections", () => {
    const bloated = Array.from({ length: 42 }, (_, i) => `tile_${i + 1}`);
    saveBentoState({ sizes: {}, order: [], hidden: [], canvasIds: bloated });
    expect(loadBentoState().canvasIds).toBeUndefined();

    const deliberate = Array.from({ length: MAX_STORED_CANVAS_TILES }, (_, i) => `tile_${i + 1}`);
    saveBentoState({ sizes: {}, order: [], hidden: [], canvasIds: [...deliberate, "tile_1"] });
    expect(loadBentoState().canvasIds).toEqual(deliberate);
  });

  it("persists chartKinds overrides and transforms drawn charts cleanly via applyChartKindOverride", () => {
    saveBentoState({ sizes: {}, order: [], hidden: [], chartKinds: { t1: "area", t2: "pie", t3: "table" } });
    expect(loadBentoState().chartKinds).toEqual({ t1: "area", t2: "pie", t3: "table" });

    const baseChart = {
      kind: "bar" as const,
      title: "Revenue",
      x: "month",
      labels: ["Oct", "Nov"],
      series: [{ name: "revenue", values: [100, 140] }],
    };
    expect(applyChartKindOverride(baseChart, "area").kind).toBe("area");
    expect(applyChartKindOverride(baseChart, "line").kind).toBe("line");
    expect(applyChartKindOverride(baseChart, "pie").kind).toBe("pie");
    expect(applyChartKindOverride(baseChart, "horizontal_bar").spec?.horizontal).toBe(true);
    expect(applyChartKindOverride(baseChart, "kpi").kind).toBe("kpi");
    expect(applyChartKindOverride(baseChart, "table").kind).toBe("table");
    expect(applyChartKindOverride(baseChart, "donut").kind).toBe("donut");
    expect(applyChartKindOverride(baseChart, "waterfall").kind).toBe("waterfall");
    expect(applyChartKindOverride(baseChart, "funnel").kind).toBe("funnel");
    expect(applyChartKindOverride(baseChart, "histogram").kind).toBe("histogram");

    const multiSeries = {
      ...baseChart,
      labels: ["Oct", "Nov", "Dec", "Jan"],
      series: [
        { name: "revenue", values: [100, 140, 160, 180] },
        { name: "margin", values: [30, 42, 48, 55] },
      ],
    };
    const stacked = applyChartKindOverride(multiSeries, "stacked_bar");
    expect(stacked.kind).toBe("bar");
    expect(stacked.spec?.stacked).toBe(true);
    const combo = applyChartKindOverride(multiSeries, "combo");
    expect(combo.kind).toBe("combo");
    expect(combo.series[0].axis).toBeNull();
    expect(combo.series[1].axis).toBe("right");
    const scatter = applyChartKindOverride(multiSeries, "scatter");
    expect(scatter.kind).toBe("scatter");
    expect(scatter.xs).toEqual([100, 140, 160, 180]);
    expect(applyChartKindOverride(multiSeries, "heatmap").kind).toBe("heatmap");

    const kinds = compatibleChartKinds(multiSeries).map((k) => k.kind);
    expect(kinds).toEqual(
      expect.arrayContaining(["bar", "horizontal_bar", "stacked_bar", "line", "area", "pie", "donut", "combo", "waterfall", "funnel", "scatter", "heatmap", "histogram", "kpi", "table"]),
    );

    const negChart = {
      ...baseChart,
      series: [{ name: "delta", values: [-10, 20] }],
    };
    const negKinds = compatibleChartKinds(negChart).map((k) => k.kind);
    expect(negKinds).not.toContain("pie");
    expect(negKinds).not.toContain("donut");
    expect(negKinds).not.toContain("funnel");
  });

  it("synthesizes a plottable DrawnChart from any raw tabular result so no tile is locked to table-only", () => {
    const rawTable = baseResult({
      drawn: null,
      columns: ["supplier", "open_value", "open_value_currency"],
      rows: [
        ["DSM", "12000", "USD"],
        ["BASF", "8500", "USD"],
      ],
      row_count: 2,
    });
    const drawn = rowsToDrawnChart(baseInfo, rawTable);
    expect(drawn).not.toBeNull();
    expect(drawn?.kind).toBe("bar");
    expect(drawn?.labels).toEqual(["DSM", "BASF"]);
    expect(drawn?.series[0]).toEqual({ name: "open_value", values: [12000, 8500] });
    expect(drawn?.currency).toBe("USD");
  });

  it("appends days unit on supplier lead time KPI headlines and prioritizes executive revenue/margin/AR on default canvas", () => {
    const leadItem: InsightInfo = {
      ...baseInfo,
      id: "supplier_lead_time",
      title: "Supplier lead time: days from PO to first receipt",
      group: "Purchasing",
    };
    const leadResult = baseResult({
      ...leadItem,
      drawn: {
        kind: "bar",
        title: leadItem.title,
        x: "supplier",
        labels: ["Supplier A", "Supplier B"],
        series: [{ name: "median_days", values: [56, 12] }],
      },
    });
    const kpi = extractKpiSummary(leadItem, leadResult);
    expect(kpi?.headline).toBe("56 days");

    const catalog: InsightInfo[] = [
      { ...baseInfo, id: "measure_invoices_issued", group: "Measures: Finance" },
      { ...baseInfo, id: "measure_batches_produced", group: "Measures: Operations" },
      { ...baseInfo, id: "measure_revenue", group: "Measures: Finance" },
      { ...baseInfo, id: "measure_gross_margin", group: "Measures: Finance" },
      { ...baseInfo, id: "receivables_to_chase", group: "Finance" },
      { ...baseInfo, id: "measure_orders_booked", group: "Measures: Sales" },
      { ...baseInfo, id: "measure_late_orders", group: "Measures: Customer Service" },
      { ...baseInfo, id: "supplier_lead_time", group: "Purchasing" },
      { ...baseInfo, id: "measure_batches_on_hold", group: "Measures: Quality" },
    ];
    const defaults = pickDefaultCanvasIds(catalog, 6);
    expect(defaults.slice(0, 3)).toEqual(["measure_revenue", "measure_gross_margin", "receivables_to_chase"]);
    expect(defaults).not.toContain("measure_batches_on_hold");
  });

  it("filters withheld Finance starter cards out of My charts for non-Finance work viewers (P1-4)", () => {
    const catalog: InsightInfo[] = [
      { ...baseInfo, id: "measure_revenue", group: "Measures: Finance" },
      { ...baseInfo, id: "measure_gross_margin", group: "Measures: Finance" },
      { ...baseInfo, id: "receivables_to_chase", group: "Finance" },
      { ...baseInfo, id: "measure_open_orders", group: "Measures: Customer Service" },
      { ...baseInfo, id: "measure_late_orders", group: "Measures: Customer Service" },
      { ...baseInfo, id: "measure_late_purchase_orders", group: "Measures: Purchasing" },
      { ...baseInfo, id: "stock_vs_open_orders", group: "Operations" },
      { ...baseInfo, id: "measure_batches_produced", group: "Measures: Operations" },
      { ...baseInfo, id: "supplier_lead_time", group: "Purchasing" },
    ];
    const withheld = new Set(["measure_revenue", "measure_gross_margin", "receivables_to_chase"]);
    const opsCanvas = roleCanvasIds(undefined, catalog, 6, {
      homeFit: { basis: "work", measures: ["measure_open_orders", "measure_late_purchase_orders", "measure_late_orders"] },
      withheldIds: withheld,
    });
    expect(opsCanvas.slice(0, 3)).toEqual([
      "measure_open_orders",
      "measure_late_purchase_orders",
      "measure_late_orders",
    ]);
    expect(opsCanvas).not.toContain("measure_revenue");
    expect(opsCanvas).not.toContain("measure_gross_margin");
    expect(opsCanvas).not.toContain("receivables_to_chase");

    const allWithheldResult: InsightResult = {
      id: "measure_revenue",
      title: "Revenue invoiced",
      columns: ["month", "value", "row_count", "unread_cells"],
      rows: [["2026-11-01", null, "42", "42"]],
      row_count: 1,
    } as unknown as InsightResult;
    expect(isInsightResultWithheld(allWithheldResult)).toBe(true);
  });
});
