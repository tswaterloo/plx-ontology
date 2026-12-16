import { full, short } from "@/components/charts/scale";
import { orderAndFillMonths } from "@/lib/time-axis";
import type { Answer, InsightInfo, InsightResult } from "@/lib/types";

export type BentoSize = "s" | "m" | "l" | "full";
export type BentoHeight = "compact" | "standard" | "tall";
export type TileChartKind =
  | "bar"
  | "horizontal_bar"
  | "stacked_bar"
  | "line"
  | "area"
  | "pie"
  | "donut"
  | "scatter"
  | "histogram"
  | "heatmap"
  | "waterfall"
  | "funnel"
  | "combo"
  | "kpi"
  | "table";
type DrawnChart = NonNullable<Answer["charts"]>[number];

export interface BentoState {
  sizes: Record<string, BentoSize>;
  order: string[];
  hidden: string[];
  heights?: Record<string, BentoHeight>;
  canvasIds?: string[];
  chartKinds?: Record<string, TileChartKind>;
}

export const BENTO_STORAGE_KEY = "plx.insights.bento.v1";
export const DEFAULT_CANVAS_TILES = 6;
export const MAX_STORED_CANVAS_TILES = 16;

export const EMPTY_BENTO_STATE: BentoState = {
  sizes: {},
  order: [],
  hidden: [],
};

export const BENTO_SIZE_OPTIONS: readonly {
  size: BentoSize;
  short: string;
  name: string;
  label: string;
  cols: number;
}[] = [
  { size: "s", short: "S", name: "Compact", label: "Compact (4 columns)", cols: 4 },
  { size: "m", short: "M", name: "Standard", label: "Standard (6 columns)", cols: 6 },
  { size: "l", short: "L", name: "Wide", label: "Wide (8 columns)", cols: 8 },
  { size: "full", short: "Full", name: "Full", label: "Full width (12 columns)", cols: 12 },
];

export const BENTO_HEIGHT_OPTIONS: readonly {
  height: BentoHeight;
  label: string;
}[] = [
  { height: "compact", label: "Compact" },
  { height: "standard", label: "Medium" },
  { height: "tall", label: "Tall" },
];

export const BENTO_SIZE_COLS: Record<BentoSize, number> = {
  s: 4,
  m: 6,
  l: 8,
  full: 12,
};

export const BENTO_SIZE_NAMES: Record<BentoSize, string> = {
  s: "Compact",
  m: "Half",
  l: "Wide",
  full: "Full",
};

export const BENTO_HEIGHT_NAMES: Record<BentoHeight, string> = {
  compact: "Compact",
  standard: "Medium",
  tall: "Tall",
};

export const BENTO_COL_SPAN: Record<BentoSize, string> = {
  s: "lg:col-span-4",
  m: "lg:col-span-6",
  l: "lg:col-span-8",
  full: "lg:col-span-12",
};

/** Crisp max-height constraints for chart containers per Bento tile size so tiles stay balanced. */
export const BENTO_CHART_BOX: Record<BentoSize, string> = {
  s: "[&_svg[data-chart-svg]]:max-h-[240px] [&_svg[data-chart-svg]]:w-full",
  m: "[&_svg[data-chart-svg]]:max-h-[290px] [&_svg[data-chart-svg]]:w-full",
  l: "[&_svg[data-chart-svg]]:max-h-[320px] [&_svg[data-chart-svg]]:w-full",
  full: "[&_svg[data-chart-svg]]:max-h-[340px] [&_svg[data-chart-svg]]:w-full",
};

export const BENTO_HEIGHT_BOX: Record<BentoHeight, string> = {
  compact: "[&_svg[data-chart-svg]]:max-h-[200px] [&_svg[data-chart-svg]]:w-full",
  standard: "[&_svg[data-chart-svg]]:max-h-[290px] [&_svg[data-chart-svg]]:w-full",
  tall: "[&_svg[data-chart-svg]]:max-h-[380px] [&_svg[data-chart-svg]]:w-full",
};

const VALID_SIZES = new Set<BentoSize>(["s", "m", "l", "full"]);
const VALID_HEIGHTS = new Set<BentoHeight>(["compact", "standard", "tall"]);
const VALID_CHART_KINDS = new Set<TileChartKind>([
  "bar",
  "horizontal_bar",
  "stacked_bar",
  "line",
  "area",
  "pie",
  "donut",
  "scatter",
  "histogram",
  "heatmap",
  "waterfall",
  "funnel",
  "combo",
  "kpi",
  "table",
]);
const CURRENCY_CODE = /^[A-Z]{3}$/;

export interface ChartKindOption {
  kind: TileChartKind;
  label: string;
}

export const ALL_TILE_CHART_KINDS: readonly ChartKindOption[] = [
  { kind: "bar", label: "Bar" },
  { kind: "horizontal_bar", label: "H-Bar" },
  { kind: "stacked_bar", label: "Stacked" },
  { kind: "line", label: "Line" },
  { kind: "area", label: "Area" },
  { kind: "pie", label: "Pie" },
  { kind: "donut", label: "Donut" },
  { kind: "combo", label: "Combo" },
  { kind: "waterfall", label: "Waterfall" },
  { kind: "funnel", label: "Funnel" },
  { kind: "scatter", label: "Scatter" },
  { kind: "heatmap", label: "Heatmap" },
  { kind: "histogram", label: "Histogram" },
  { kind: "kpi", label: "KPI" },
  { kind: "table", label: "Table" },
];

export function isBentoSize(v: unknown): v is BentoSize {
  return typeof v === "string" && VALID_SIZES.has(v as BentoSize);
}

export function isBentoHeight(v: unknown): v is BentoHeight {
  return typeof v === "string" && VALID_HEIGHTS.has(v as BentoHeight);
}

export function isTileChartKind(v: unknown): v is TileChartKind {
  return typeof v === "string" && VALID_CHART_KINDS.has(v as TileChartKind);
}

/** Pure: synthesize a plottable DrawnChart from any tabular InsightResult so no table tile is locked out of chart views. */
export function rowsToDrawnChart(item: InsightInfo, result?: InsightResult | null): DrawnChart | null {
  if (!result || result.not_measurable) return null;
  if (result.drawn) return result.drawn;
  const cols = result.columns ?? [];
  const rows = result.rows ?? [];
  if (cols.length === 0 || rows.length === 0) return null;

  const isCurrencyCol = (c: string) => /(^|_)(currency|currency_code|ccy)$/i.test(c);
  const isIdCol = (c: string) => /(^|_)(id|uuid|key)$/i.test(c);
  const numCols: number[] = [];
  let labelIdx = -1;

  for (let j = 0; j < cols.length; j++) {
    const filled = rows.map((r) => r[j]).filter((v): v is string => v !== null && v !== undefined && v.trim() !== "");
    if (filled.length === 0) continue;
    const allNum = filled.every((v) => /^-?\d+(?:\.\d+)?$/.test(v.trim()));
    if (allNum && !isIdCol(cols[j])) {
      numCols.push(j);
    } else if (labelIdx < 0 && !isCurrencyCol(cols[j])) {
      labelIdx = j;
    }
  }
  if (numCols.length === 0) return null;
  if (labelIdx < 0) labelIdx = 0;

  const firstNumCol = cols[numCols[0]];
  const ccyIdx = cols.findIndex((c) => c === `${firstNumCol}_currency` || isCurrencyCol(c));
  let currency: string | null = null;
  if (ccyIdx >= 0) {
    const codes = new Set(
      rows
        .map((r) => (r[ccyIdx] ?? "").trim())
        .filter((v) => CURRENCY_CODE.test(v)),
    );
    if (codes.size === 1) currency = [...codes][0];
  }

  const labels = rows.map((r, i) => {
    const raw = labelIdx === numCols[0] ? `Row ${i + 1}` : (r[labelIdx] ?? "").trim();
    return raw || `Row ${i + 1}`;
  });
  const series = numCols.slice(0, 6).map((j) => ({
    name: cols[j],
    values: rows.map((r) => parseNumeric(r[j])),
  }));
  const isTime = /(^|_)(date|day|week|month|quarter|year|period)s?$/i.test(cols[labelIdx])
    || (labels.length >= 2 && labels.every((l) => /^\d{4}-\d{2}/.test(l)));
  const defaultKind: DrawnChart["kind"] = rows.length === 1 && series.length === 1 ? "kpi" : isTime ? "line" : "bar";

  const ordered = isTime ? orderAndFillMonths(labels, series) : { labels, series };
  return {
    kind: defaultKind,
    title: item.title,
    x: cols[labelIdx],
    labels: ordered.labels,
    series: ordered.series,
    currency,
    as_of: result.as_of ?? null,
    sql: result.sql,
    spec: { kind: defaultKind, x: cols[labelIdx], y: series.map((s) => s.name) },
  } as DrawnChart;
}

/** Pure: chart kinds compatible with a chart's data shape (always includes core switches + fitting advanced kinds). */
export function compatibleChartKinds(chart?: DrawnChart | null, result?: InsightResult | null): ChartKindOption[] {
  const base = chart ?? (result ? rowsToDrawnChart({ id: result.id, title: result.title, about: result.about, group: result.group, saved: result.saved, question: result.question ?? null, schedule: result.schedule, notify: result.notify, chart: result.chart ?? null }, result) : null);
  if (!base) {
    return [{ kind: "table", label: "Table" }];
  }
  const primarySeries = base.series.length > 0 ? base.series : (base.panels?.[0]?.series ?? []);
  const primaryLabels = base.labels.length > 0 ? base.labels : (base.panels?.[0]?.labels ?? []);
  const primaryVals = (primarySeries[0]?.values ?? []).filter((v): v is number => typeof v === "number" && Number.isFinite(v));
  const hasPos = primaryVals.some((v) => v > 0);
  const hasNeg = primaryVals.some((v) => v < 0);
  const multiSeries = primarySeries.length >= 2;
  const multiPoint = primaryLabels.length >= 2;
  const isFaceted = Boolean(base.panels && base.panels.length > 0);

  const allowed = new Set<TileChartKind>(["bar", "horizontal_bar", "line", "area", "kpi", "table"]);
  if (hasPos && !hasNeg) {
    allowed.add("pie");
    allowed.add("donut");
  }
  if (multiSeries && multiPoint) {
    allowed.add("stacked_bar");
    if (!isFaceted) {
      allowed.add("combo");
      allowed.add("scatter");
      allowed.add("heatmap");
    }
  }
  if (multiPoint && !isFaceted && primaryVals.length >= 2) {
    allowed.add("waterfall");
    if (hasPos && !hasNeg && primaryVals.length <= 12) {
      allowed.add("funnel");
    }
    if (primaryVals.length >= 4) {
      allowed.add("histogram");
    }
  }
  return ALL_TILE_CHART_KINDS.filter((opt) => allowed.has(opt.kind));
}

/** Pure: apply a user-selected chart kind override to a drawn chart without mutating it. */
export function applyChartKindOverride(chart: DrawnChart, override?: TileChartKind): DrawnChart {
  if (!override) return chart;
  const baseSeries = chart.series.length > 0 ? chart.series : (chart.panels?.[0]?.series ?? []);
  const yCols = baseSeries.map((s) => s.name).filter(Boolean);
  const baseSpec = chart.spec ?? { kind: chart.kind, x: chart.x ?? null, y: yCols };
  if (override === "horizontal_bar") {
    return { ...chart, kind: "bar", spec: { ...baseSpec, kind: "bar", horizontal: true, stacked: false } };
  }
  if (override === "bar") {
    return { ...chart, kind: "bar", spec: { ...baseSpec, kind: "bar", horizontal: false, stacked: false } };
  }
  if (override === "stacked_bar") {
    return { ...chart, kind: "bar", spec: { ...baseSpec, kind: "bar", horizontal: false, stacked: true } };
  }
  if (override === "line") {
    return { ...chart, kind: "line", spec: { ...baseSpec, kind: "line", horizontal: false, stacked: false } };
  }
  if (override === "area") {
    return { ...chart, kind: "area", spec: { ...baseSpec, kind: "area", horizontal: false } };
  }
  if (override === "pie" || override === "donut") {
    const primaryVals = baseSeries[0]?.values ?? [];
    const hasNeg = primaryVals.some((v) => typeof v === "number" && v < 0);
    const hasPos = primaryVals.some((v) => typeof v === "number" && v > 0);
    if (hasNeg || !hasPos) return chart;
    return {
      ...chart,
      kind: override,
      series: chart.series.length > 0 ? chart.series.slice(0, 1) : chart.series,
      spec: { ...baseSpec, kind: override, horizontal: false },
    };
  }
  if (override === "combo") {
    if (chart.series.length < 2) {
      return { ...chart, kind: "bar", spec: { ...baseSpec, kind: "bar", horizontal: false } };
    }
    const comboSeries = chart.series.map((s, idx) => ({
      ...s,
      axis: idx === chart.series.length - 1 ? ("right" as const) : null,
    }));
    return {
      ...chart,
      kind: "combo",
      series: comboSeries,
      spec: { ...baseSpec, kind: "combo", horizontal: false },
    };
  }
  if (override === "waterfall") {
    return {
      ...chart,
      kind: "waterfall",
      series: chart.series.length > 0 ? chart.series.slice(0, 1) : chart.series,
      spec: { ...baseSpec, kind: "waterfall", horizontal: false },
    };
  }
  if (override === "funnel") {
    const primaryVals = baseSeries[0]?.values ?? [];
    const hasNeg = primaryVals.some((v) => typeof v === "number" && v < 0);
    const hasPos = primaryVals.some((v) => typeof v === "number" && v > 0);
    if (hasNeg || !hasPos) return chart;
    return {
      ...chart,
      kind: "funnel",
      series: chart.series.length > 0 ? chart.series.slice(0, 1) : chart.series,
      spec: { ...baseSpec, kind: "funnel", horizontal: false },
    };
  }
  if (override === "scatter") {
    if (chart.xs && chart.xs.length === chart.labels.length) {
      return { ...chart, kind: "scatter", spec: { ...baseSpec, kind: "scatter" } };
    }
    if (chart.series.length >= 2) {
      const xs = chart.series[0].values.map((v, i) => (typeof v === "number" && Number.isFinite(v) ? v : i + 1));
      return {
        ...chart,
        kind: "scatter",
        x: chart.series[0].name,
        xs,
        series: chart.series.slice(1),
        spec: { ...baseSpec, kind: "scatter", x: chart.series[0].name, label: chart.x ?? undefined },
      };
    }
    return {
      ...chart,
      kind: "scatter",
      xs: chart.labels.map((_, i) => i + 1),
      spec: { ...baseSpec, kind: "scatter" },
    };
  }
  if (override === "heatmap") {
    return { ...chart, kind: "heatmap", spec: { ...baseSpec, kind: "heatmap" } };
  }
  if (override === "histogram") {
    return {
      ...chart,
      kind: "histogram",
      series: chart.series.length > 0 ? chart.series.slice(0, 1) : chart.series,
      spec: { ...baseSpec, kind: "histogram", horizontal: false },
    };
  }
  if (override === "kpi") {
    return { ...chart, kind: "kpi", spec: { ...baseSpec, kind: "kpi", horizontal: false } };
  }
  if (override === "table") {
    return { ...chart, kind: "table", spec: { ...baseSpec, kind: "table" } };
  }
  return chart;
}

/** Format a live resize ghost badge label such as "Wide · Tall" or "Half · Medium". */
export function formatResizeBadge(size: BentoSize, height?: BentoHeight): string {
  const wLabel = BENTO_SIZE_NAMES[size];
  const hLabel = BENTO_HEIGHT_NAMES[height ?? "standard"];
  return `${wLabel} · ${hLabel}`;
}

/** Snap a continuous 12-column pointer drag estimate to the closest valid Bento width. */
export function snapColsToBentoSize(cols: number): BentoSize {
  if (cols <= 5) return "s";
  if (cols <= 7) return "m";
  if (cols <= 10) return "l";
  return "full";
}

/** Snap a continuous pixel height drag estimate to a clean chart height preset. */
export function snapHeightDeltaToBentoHeight(start: BentoHeight, deltaY: number): BentoHeight {
  const levels: BentoHeight[] = ["compact", "standard", "tall"];
  const idx = levels.indexOf(start);
  const shift = deltaY >= 56 ? 1 : deltaY <= -56 ? -1 : 0;
  return levels[Math.max(0, Math.min(levels.length - 1, idx + shift))];
}

/** Cycle through Bento widths for one-click resize. */
export function nextBentoSize(current: BentoSize): BentoSize {
  if (current === "s") return "m";
  if (current === "m") return "l";
  if (current === "l") return "full";
  return "s";
}

const CURATED_DOMAIN_PRIORITY = [
  "Finance",
  "Sales",
  "Purchasing",
  "Operations",
  "Quality",
  "Customers",
  "Team",
];

/** Consolidate overlapping raw group/owner names into ~7 crisp executive business domains. */
export function normalizeInsightDomain(rawGroup: string): string {
  const base = rawGroup.replace(/^Measures:\s*/i, "").trim();
  if (!base) return "Other";
  if (/^(?:qa\/qc|qa|qc|quality)$/i.test(base)) return "Quality";
  if (/^(?:customer\s+service|customers|service)$/i.test(base)) return "Customers";
  if (/^(?:operations|production|manufacturing|warehouse|plant)$/i.test(base)) return "Operations";
  if (/^(?:team|org|waiting|decisions|people|leadership|company)$/i.test(base)) return "Team";
  return base;
}

/**
 * Pick a calm, scannable executive canvas (default 6 tiles) instead of dumping 30+ tiles
 * all at once on first open. Always keeps user-pinned tiles first, then balances across
 * top business domains. For small sets (<= 8 items), returns all items.
 */
/** Measures that are frequently empty or flat-zero for general readers; keep in Explore/Library, never force onto default Canvas. */
const LOW_SIGNAL_DEFAULT_IDS = new Set([
  "measure_mail_sent",
  "measure_mail_received",
  "measure_batches_on_hold",
  "measure_batch_reject_rate",
  "measure_batches_rejected",
  "measure_cost_looks_wrong",
]);

/** High-signal executive & operational KPIs/tables leading with revenue, margin, overdue AR, orders, and supply chain. */
const PREFERRED_DEFAULT_CANVAS_IDS = [
  "measure_revenue",
  "measure_gross_margin",
  "receivables_to_chase",
  "measure_orders_booked",
  "measure_late_orders",
  "supplier_lead_time",
  "measure_late_purchase_orders",
  "stock_vs_open_orders",
  "approvals_waiting",
] as const;

export function pickDefaultCanvasIds(items: readonly InsightInfo[], max = DEFAULT_CANVAS_TILES): string[] {
  if (items.length <= 8) return items.map((it) => it.id);
  const picked: string[] = [];
  const seen = new Set<string>();
  const add = (id: string) => {
    if (seen.has(id) || picked.length >= max) return;
    seen.add(id);
    picked.push(id);
  };

  // 1. Always keep user-pinned tiles first
  for (const it of items) {
    if (it.saved) add(it.id);
  }

  // 2. Prioritize curated high-signal charts/tables that actually carry live non-empty data
  const byId = new Map(items.map((it) => [it.id, it]));
  for (const id of PREFERRED_DEFAULT_CANVAS_IDS) {
    if (picked.length >= max) break;
    if (byId.has(id)) add(id);
  }

  // 3. One representative tile per priority domain (skipping low-signal empty/all-zero defaults)
  const domainOf = (g: string) => g.replace(/^Measures:\s*/i, "");
  for (const dom of CURATED_DOMAIN_PRIORITY) {
    if (picked.length >= max) break;
    const candidates = items.filter((it) => !seen.has(it.id) && !LOW_SIGNAL_DEFAULT_IDS.has(it.id) && domainOf(it.group) === dom);
    if (candidates.length === 0) continue;
    const best =
      candidates.find((it) => Boolean(it.measure) && Boolean(it.chart)) ??
      candidates.find((it) => Boolean(it.chart)) ??
      candidates[0];
    add(best.id);
  }

  // 4. Fill remaining slots with governed measures or top items (skipping low-signal unless needed)
  for (const it of items) {
    if (picked.length >= max) break;
    if (it.measure && !LOW_SIGNAL_DEFAULT_IDS.has(it.id)) add(it.id);
  }
  for (const it of items) {
    if (picked.length >= max) break;
    if (!LOW_SIGNAL_DEFAULT_IDS.has(it.id)) add(it.id);
  }
  for (const it of items) {
    if (picked.length >= max) break;
    add(it.id);
  }

  return picked;
}

/** Smart default Bento span based on chart type, panel count, and data shape. */
export function defaultTileSize(item: InsightInfo, result?: InsightResult | null): BentoSize {
  const drawn = result?.drawn ?? null;
  const kind = drawn?.kind ?? item.chart?.kind ?? null;

  // Multi-panel small multiples need full row width to breathe without squeezing labels
  if (drawn?.panels && drawn.panels.length >= 2) {
    return "full";
  }

  // Dedicated KPI or compact single-row summary -> sleek 4-col executive card
  if (kind === "kpi") return "s";
  if (!drawn && result && result.row_count <= 1 && result.columns.length <= 3) {
    return "s";
  }
  if (drawn && !drawn.panels?.length && drawn.labels.length === 1 && drawn.series.length === 1 && kind === "bar") {
    return "m";
  }

  // Wide tables or heatmaps read cleanest across 12 columns
  if (kind === "heatmap") return "full";
  if ((kind === "table" || (!drawn && result)) && (result?.columns.length ?? 0) >= 6) {
    return "full";
  }

  // Time-series and combo trends pair cleanly at 6 columns (or 12 if dense) to avoid ragged 8+6 row gaps
  if (kind === "line" || kind === "area" || kind === "combo") {
    const pts = drawn?.labels.length ?? 0;
    return pts >= 14 ? "full" : "m";
  }

  // Standard breakdowns (bar, stacked_bar, pie, donut, funnel, scatter) -> half-width 6-col tile
  return "m";
}

const DEFAULT_EXECUTIVE_CANVAS_SET = new Set<string>(PREFERRED_DEFAULT_CANVAS_IDS.slice(0, DEFAULT_CANVAS_TILES));

/** A tile that shows rows as a table (its drawn kind, or rows with no drawing). */
function isTableTile(item: InsightInfo | undefined, result: InsightResult | null | undefined): boolean {
  const kind = result?.drawn?.kind ?? item?.chart?.kind ?? null;
  return kind === "table" || (!result?.drawn && !!result && result.row_count > 1);
}

/**
 * Pure: compute balanced 12-column row widths for canvas tiles that do not have explicit user overrides.
 * Ensures the 6 default executive tiles sit in clean [6, 6], [6, 6], [6, 6] rows with zero half-row voids,
 * and prevents any lone 4-col or trailing 6-col tile from leaving an awkward empty gap on the canvas.
 */
export function balanceCanvasSizes(
  items: readonly InsightInfo[],
  results: Record<string, InsightResult | null | undefined>,
  userSizes: Record<string, BentoSize>,
  // a tile alone on its row widens to the full row (My charts); the All view's area grids keep a
  // lone tile its own size (one KPI stretched across the page reads as a banner)
  fillLone = true,
): Record<string, BentoSize> {
  const out: Record<string, BentoSize> = {};
  const isDefaultExecSix =
    items.length === DEFAULT_CANVAS_TILES &&
    items.every((it) => DEFAULT_EXECUTIVE_CANVAS_SET.has(it.id) && !userSizes[it.id]);

  if (isDefaultExecSix) {
    for (const it of items) {
      out[it.id] = "m";
    }
    return out;
  }

  for (const it of items) {
    out[it.id] = userSizes[it.id] ?? defaultTileSize(it, results[it.id]);
  }
  const itemsById = new Map(items.map((it) => [it.id, it]));

  // Pack rows greedily and promote non-overridden compact/half tiles that would leave awkward voids
  let i = 0;
  while (i < items.length) {
    let rowCols = 0;
    const rowIds: string[] = [];
    while (i < items.length) {
      const id = items[i].id;
      const cols = BENTO_SIZE_COLS[out[id]];
      if (rowCols > 0 && rowCols + cols > 12) break;
      rowIds.push(id);
      rowCols += cols;
      i += 1;
      if (rowCols === 12) break;
    }
    if (rowCols < 12) {
      const flexible = rowIds.filter((id) => !userSizes[id]);
      if (rowIds.length === 1 && flexible.length === 1) {
        if (fillLone) out[rowIds[0]] = "full";
      } else if (rowIds.length === 2 && rowCols === 10) {
        // a half-width table beside a figure takes the room (12-15 walk: a cramped late-PO table
        // beside a KPI and an empty third of the row); otherwise the figure widens to half
        const tableFlex = flexible.find((id) => out[id] === "m" && isTableTile(itemsById.get(id), results[id]));
        const smallFlex = flexible.find((id) => out[id] === "s");
        if (tableFlex) out[tableFlex] = "l";
        else if (smallFlex) out[smallFlex] = "m";
      } else if (rowIds.length === 2 && rowCols === 8 && flexible.length >= 2) {
        out[flexible[0]] = "m";
        out[flexible[1]] = "m";
      }
    }
  }

  return out;
}

export interface KpiSummary {
  headline: string;
  rawValue: number;
  label: string;
  deltaPct: number | null;
  deltaLabel: string | null;
  positive: boolean | null;
  sparkline: number[];
  sparkLabels: string[];
  currency: string | null;
  kind: "kpi" | "series";
}

function parseNumeric(v: string | number | null | undefined): number | null {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v !== "string") return null;
  const trimmed = v.trim();
  if (!trimmed || !/^-?\d+(?:\.\d+)?$/.test(trimmed)) return null;
  const n = Number(trimmed);
  return Number.isFinite(n) ? n : null;
}

const PCT_METRIC_RE = /(?:^|[_\s-])(?:pct|percent|percentage|rate|share|yield|score|sla|attainment|on_time)(?:$|[_\s-])/i;
const DAYS_METRIC_RE = /(?:^|[_\s-])(?:days?|lead_time|cycle_time|turnaround|aging)(?:$|[_\s-])/i;

/** True when a metric represents a duration measured in days (e.g. Supplier lead time). */
export function isDaysMetric(
  item: InsightInfo,
  seriesName?: string | null,
  currency?: string | null,
): boolean {
  if (currency) return false;
  const unit = (item.measure as { unit?: string } | null | undefined)?.unit ?? "";
  if (/\bdays?\b/i.test(unit)) return true;
  if (seriesName && /\bdays?\b|median_days|lead_days/i.test(seriesName)) return true;
  if (DAYS_METRIC_RE.test(item.id ?? "") || /\blead time\b|\bdays\b/i.test(item.title ?? "")) return true;
  return false;
}

/** True when the chart's X-axis represents chronological time periods (months, weeks, dates). */
export function isTimeSeriesChart(drawn?: InsightResult["drawn"] | null): boolean {
  if (!drawn) return false;
  const labels = drawn.labels ?? drawn.panels?.[0]?.labels ?? [];
  if ((drawn as { trend?: boolean }).trend) return true;
  if (/(^|_)(date|day|week|month|quarter|year|period)s?$/i.test(String((drawn as { x?: string }).x ?? ""))) {
    return true;
  }
  return (
    labels.length > 0 &&
    labels.every(
      (l) =>
        /^\d{4}-\d{2}(-\d{2})?/.test(String(l)) ||
        /^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)(?:\s+\d{4})?$/i.test(String(l).trim()),
    )
  );
}

/** True when a metric represents a rate or percentage (e.g. Batch reject rate) without a currency unit. */
export function isPercentageMetric(
  item: InsightInfo,
  seriesName?: string | null,
  currency?: string | null,
): boolean {
  if (currency) return false;
  const unit = (item.measure as { unit?: string } | null | undefined)?.unit ?? "";
  if (/%|percent|pct|rate/i.test(unit)) return true;
  if (seriesName && PCT_METRIC_RE.test(seriesName)) return true;
  if (PCT_METRIC_RE.test(item.title ?? "") || PCT_METRIC_RE.test(item.id ?? "")) return true;
  return false;
}

function formatKpiHeadline(value: number, currency: string | null, isPct: boolean, compactBig = false, isDays = false): string {
  if (currency) return `${compactBig ? short(value) : full(value, null)} ${currency}`;
  if (isPct) return `${full(value, null)}%`;
  if (isDays) return `${full(value, null)} ${Math.abs(value) === 1 ? "day" : "days"}`;
  if (compactBig && Math.abs(value) >= 1e4) return short(value);
  return full(value, null);
}

const GENERIC_KPI_LABEL_RE = /^(?:value|count|n|total|amount|metric|val|num|number)$/i;

const HUMAN_KPI_SUBTITLE_BY_ID: Record<string, string> = {
  measure_late_orders: "Open orders past promised date",
  measure_late_purchase_orders: "Open POs past promised receipt date",
  measure_open_orders: "Open sales orders right now",
  measure_batches_on_hold: "Production batches on hold",
  measure_stock_on_hand: "Finished goods on hand",
};

function cleanKpiLabel(item: InsightInfo, raw?: string | null): string {
  const trimmed = (raw ?? "").trim();
  if (trimmed && !GENERIC_KPI_LABEL_RE.test(trimmed)) {
    const spaced = trimmed.replace(/_/g, " ").trim();
    if (/^[a-z]/.test(spaced)) {
      return (spaced[0].toUpperCase() + spaced.slice(1)).replace(/\bPos\b/g, "POs").replace(/\bPo\b/g, "PO");
    }
    return spaced;
  }
  if (HUMAN_KPI_SUBTITLE_BY_ID[item.id]) return HUMAN_KPI_SUBTITLE_BY_ID[item.id];
  const def = (item.measure?.definition ?? "").trim();
  if (def) {
    const firstSentence = def.split(/[.;]/)[0]?.trim() ?? "";
    if (firstSentence && firstSentence.length <= 54) return firstSentence;
  }
  return item.title;
}

/**
 * Extract an executive KPI summary (headline figure, delta %, and mini-sparkline/bars)
 * for KPI tiles, single-row summaries, or single-series measures rendered in a compact 4-col card.
 */
export function extractKpiSummary(
  item: InsightInfo,
  result?: InsightResult | null,
): KpiSummary | null {
  if (!result || result.not_measurable) return null;
  const drawn = result.drawn;

  // Case 1: Explicit KPI chart from server
  if (drawn && drawn.kind === "kpi" && !drawn.panels?.length) {
    const firstSeries = drawn.series[0];
    if (!firstSeries) return null;
    const nums = firstSeries.values.map((v) => (typeof v === "number" && Number.isFinite(v) ? v : null));
    const valid = nums.filter((v): v is number => v !== null);
    if (valid.length === 0) return null;
    const latest = valid[valid.length - 1];
    const prev = valid.length >= 2 ? valid[valid.length - 2] : null;
    const isTime = isTimeSeriesChart(drawn);
    const deltaPct = isTime && prev !== null && prev !== 0 ? ((latest - prev) / Math.abs(prev)) * 100 : null;
    const currency = drawn.currency && CURRENCY_CODE.test(drawn.currency) ? drawn.currency : null;
    const isPct = isPercentageMetric(item, firstSeries.name, currency);
    const isDays = isDaysMetric(item, firstSeries.name, currency);
    const rawLbl = drawn.labels[drawn.labels.length - 1] || firstSeries.name || item.title;
    return {
      headline: formatKpiHeadline(latest, currency, isPct, Boolean(currency), isDays),
      rawValue: latest,
      label: isTime ? rawLbl : cleanKpiLabel(item, rawLbl),
      deltaPct,
      deltaLabel: isTime && prev !== null ? `vs ${short(prev)}` : null,
      positive: deltaPct === null ? null : deltaPct >= 0,
      sparkline: valid.slice(-12),
      sparkLabels: drawn.labels.slice(-12),
      currency,
      kind: "kpi",
    };
  }

  // Case 2: Single-row tabular summary with a clear numeric metric
  if (!drawn && result.rows.length === 1 && result.columns.length > 0 && result.columns.length <= 4) {
    const row = result.rows[0];
    for (let i = result.columns.length - 1; i >= 0; i--) {
      const col = result.columns[i];
      if (/(^|_)(id|currency|currency_code|ccy)$/i.test(col)) continue;
      const n = parseNumeric(row[i]);
      if (n !== null) {
        const ccyIdx = result.columns.indexOf(`${col}_currency`);
        const ccy = ccyIdx >= 0 && CURRENCY_CODE.test(row[ccyIdx] ?? "") ? row[ccyIdx] : null;
        const isPct = isPercentageMetric(item, col, ccy);
        const isDays = isDaysMetric(item, col, ccy);
        return {
          headline: ccy ? `${full(n, ccy)}` : isPct ? `${full(n, null)}%` : isDays ? `${full(n, null)} ${Math.abs(n) === 1 ? "day" : "days"}` : full(n, null),
          rawValue: n,
          label: cleanKpiLabel(item, col),
          deltaPct: null,
          deltaLabel: null,
          positive: null,
          sparkline: [],
          sparkLabels: [],
          currency: ccy,
          kind: "kpi",
        };
      }
    }
  }

  // Case 3: Time-series or categorical single-series chart with >= 2 points
  if (drawn && !drawn.panels?.length && drawn.series.length === 1 && drawn.labels.length >= 2) {
    const s = drawn.series[0];
    const pairs: { label: string; value: number }[] = [];
    for (let i = 0; i < drawn.labels.length; i++) {
      const v = s.values[i];
      if (typeof v === "number" && Number.isFinite(v)) {
        pairs.push({ label: drawn.labels[i], value: v });
      }
    }
    if (pairs.length < 2) return null;
    const currency = drawn.currency && CURRENCY_CODE.test(drawn.currency) ? drawn.currency : null;
    const isPct = isPercentageMetric(item, s.name, currency);
    const isDays = isDaysMetric(item, s.name, currency);
    const isTime = isTimeSeriesChart(drawn);

    // Only compute period-over-period delta on genuine time series.
    // On categorical bar charts (e.g. Customers by mail, Supplier lead time), show the top entity
    // cleanly with NO nonsensical "(vs prev)" comparison between unrelated alphabetical entities.
    if (!isTime) {
      const top = pairs.reduce((best, cur) => (cur.value > best.value ? cur : best), pairs[0]);
      const head = pairs.slice(0, 12);
      return {
        headline: formatKpiHeadline(top.value, currency, isPct, true, isDays),
        rawValue: top.value,
        label: top.label,
        deltaPct: null,
        deltaLabel: null,
        positive: null,
        sparkline: head.map((p) => p.value),
        sparkLabels: head.map((p) => p.label),
        currency,
        kind: "series",
      };
    }

    const latest = pairs[pairs.length - 1];
    const prev = pairs[pairs.length - 2];
    const deltaPct = prev.value !== 0 ? ((latest.value - prev.value) / Math.abs(prev.value)) * 100 : null;
    const tail = pairs.slice(-12);
    return {
      headline: formatKpiHeadline(latest.value, currency, isPct, true, isDays),
      rawValue: latest.value,
      label: latest.label,
      deltaPct,
      deltaLabel: prev.label ? `vs ${prev.label}` : null,
      positive: deltaPct === null ? null : deltaPct >= 0,
      sparkline: tail.map((p) => p.value),
      sparkLabels: tail.map((p) => p.label),
      currency,
      kind: "series",
    };
  }

  return null;
}

/**
 * Read persisted Bento state from localStorage safely.
 * Auto-trims bloated legacy canvas selections (> 16 tiles from the old "Show all" action)
 * back to the curated 6-tile default so the dashboard never opens cluttered.
 */
export function loadBentoState(): BentoState {
  if (typeof window === "undefined") return EMPTY_BENTO_STATE;
  try {
    const raw = window.localStorage.getItem(BENTO_STORAGE_KEY);
    if (!raw) return EMPTY_BENTO_STATE;
    const parsed = JSON.parse(raw) as Partial<BentoState> | null;
    if (!parsed || typeof parsed !== "object") return EMPTY_BENTO_STATE;
    const sizes: Record<string, BentoSize> = {};
    if (parsed.sizes && typeof parsed.sizes === "object") {
      for (const [k, v] of Object.entries(parsed.sizes)) {
        if (isBentoSize(v)) sizes[k] = v;
      }
    }
    const order = Array.isArray(parsed.order)
      ? parsed.order.filter((x): x is string => typeof x === "string")
      : [];
    const hidden = Array.isArray(parsed.hidden)
      ? parsed.hidden.filter((x): x is string => typeof x === "string")
      : [];
    const out: BentoState = { sizes, order, hidden };
    if (parsed.heights && typeof parsed.heights === "object") {
      const heights: Record<string, BentoHeight> = {};
      for (const [k, v] of Object.entries(parsed.heights)) {
        if (isBentoHeight(v)) heights[k] = v;
      }
      if (Object.keys(heights).length > 0) out.heights = heights;
    }
    if (parsed.chartKinds && typeof parsed.chartKinds === "object") {
      const chartKinds: Record<string, TileChartKind> = {};
      for (const [k, v] of Object.entries(parsed.chartKinds)) {
        if (isTileChartKind(v)) chartKinds[k] = v;
      }
      if (Object.keys(chartKinds).length > 0) out.chartKinds = chartKinds;
    }
    if (Array.isArray(parsed.canvasIds)) {
      const deduped: string[] = [];
      const seen = new Set<string>();
      for (const x of parsed.canvasIds) {
        if (typeof x === "string" && !seen.has(x)) {
          seen.add(x);
          deduped.push(x);
        }
      }
      // Guard against legacy "Show all 76" bloat: auto-reset when > 16 tiles stored,
      // while preserving an intentionally empty canvas (`[]`) so users are never forced back onto defaults.
      if (deduped.length <= MAX_STORED_CANVAS_TILES) {
        out.canvasIds = deduped;
      }
    }
    return out;
  } catch {
    return EMPTY_BENTO_STATE;
  }
}

/** Persist Bento state to localStorage safely. */
export function saveBentoState(state: BentoState): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(BENTO_STORAGE_KEY, JSON.stringify(state));
  } catch {
    // storage full or unavailable
  }
}

/** Clear persisted Bento layout state. */
export function clearBentoState(): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(BENTO_STORAGE_KEY);
  } catch {
    // ignore
  }
}

export function isBentoCustomized(state: BentoState): boolean {
  return (
    Object.keys(state.sizes).length > 0 ||
    state.order.length > 0 ||
    state.hidden.length > 0 ||
    Boolean(state.heights && Object.keys(state.heights).length > 0) ||
    Boolean(state.chartKinds && Object.keys(state.chartKinds).length > 0) ||
    Boolean(state.canvasIds)
  );
}

/** Apply custom order array to an items list while preserving any new items in their original order. */
export function applyBentoOrder<T extends { id: string }>(
  items: readonly T[],
  customOrder: readonly string[],
): T[] {
  if (customOrder.length === 0) return [...items];
  const rank = new Map<string, number>();
  customOrder.forEach((id, idx) => {
    if (!rank.has(id)) rank.set(id, idx);
  });
  return items
    .map((item, origIdx) => ({ item, origIdx, r: rank.get(item.id) }))
    .sort((a, b) => {
      if (a.r !== undefined && b.r !== undefined) return a.r - b.r;
      if (a.r !== undefined) return -1;
      if (b.r !== undefined) return 1;
      return a.origIdx - b.origIdx;
    })
    .map((x) => x.item);
}

/** Reorder an id array by placing `fromId` at the index of `toId`. */
export function reorderIds(ids: readonly string[], fromId: string, toId: string): string[] {
  if (fromId === toId) return [...ids];
  const fromIdx = ids.indexOf(fromId);
  const toIdx = ids.indexOf(toId);
  if (fromIdx < 0 || toIdx < 0) return [...ids];
  const next = [...ids];
  next.splice(fromIdx, 1);
  next.splice(toIdx, 0, fromId);
  return next;
}

/** Move `id` one step up (-1) or down (+1) in an id array. */
export function moveIdStep(ids: readonly string[], id: string, dir: -1 | 1): string[] {
  const idx = ids.indexOf(id);
  const target = idx + dir;
  if (idx < 0 || target < 0 || target >= ids.length) return [...ids];
  const next = [...ids];
  [next[idx], next[target]] = [next[target], next[idx]];
  return next;
}

/** A starting canvas for the reader's part of the company (from their work roles): a mix of a
 *  headline figure, trends, a table and a comparison, from the Insights they may see; the
 *  company-wide pick fills any gap. Only used until the reader arranges their own canvas. */
const ROLE_CANVAS: { re: RegExp; ids: string[] }[] = [
  { re: /purchas|procure|buyer|supply/, ids: ["measure_late_purchase_orders", "measure_purchases_ordered", "supplier_lead_time", "measure_purchase_orders_placed", "measure_payables_open", "waiting_on_others"] },
  { re: /quality|qa|qc|regulat/, ids: ["measure_batches_on_hold", "measure_batch_reject_rate", "complaints_latest", "measure_batches_rejected", "feedback_topics", "measure_complaints_count"] },
  { re: /sales|customer|service|account/, ids: ["measure_orders_booked", "customers_waiting", "customers_lost", "measure_late_orders", "measure_order_value_booked", "customer_mail"] },
  { re: /production|operations|plant|manufactur|warehouse|shipping/, ids: ["measure_batches_produced", "stock_vs_open_orders", "measure_stock_on_hand", "measure_open_orders", "measure_late_orders", "approvals_waiting"] },
  { re: /financ|accounting|controller|payable|receivable/, ids: ["measure_revenue", "receivables_to_chase", "measure_gross_margin", "measure_payables_open", "measure_receivables_overdue_net", "revenue_this_month_outlook"] },
];
export const STARTER_CANVAS_PRESETS: readonly { key: string; label: string; ids: readonly string[] }[] = [
  { key: "executive", label: "Executive (3 KPIs)", ids: ["measure_revenue", "measure_gross_margin", "measure_orders_booked"] },
  { key: "finance", label: "Finance", ids: ["measure_revenue", "receivables_to_chase", "measure_gross_margin", "measure_payables_open"] },
  { key: "sales", label: "Sales", ids: ["measure_orders_booked", "customers_waiting", "customers_lost", "measure_late_orders"] },
  { key: "purchasing", label: "Purchasing", ids: ["measure_late_purchase_orders", "measure_purchases_ordered", "supplier_lead_time", "measure_payables_open"] },
  { key: "quality", label: "Quality", ids: ["measure_batches_on_hold", "measure_batch_reject_rate", "complaints_latest", "measure_batches_rejected"] },
];

export function predictedCanvasIds(roles?: readonly string[]): string[] {
  const saved = loadBentoState();
  if (saved.canvasIds !== undefined) return saved.canvasIds;
  const r = (roles ?? []).map((x) => x.toLowerCase());
  const pick = ROLE_CANVAS.find((p) => r.some((x) => p.re.test(x)));
  if (pick) return pick.ids.slice(0, DEFAULT_CANVAS_TILES);
  return [...PREFERRED_DEFAULT_CANVAS_IDS.slice(0, DEFAULT_CANVAS_TILES)];
}

/** Finance-restricted starter tiles that should never lead default My charts for non-Finance viewers. */
export const FINANCE_STARTER_IDS: ReadonlySet<string> = new Set([
  "measure_revenue",
  "measure_gross_margin",
  "receivables_to_chase",
  "measure_receivables_overdue_net",
]);

/** True when a tile's result has all amount/value cells withheld by RBAC (`unread_cells === row_count` or all-null values). */
export function isInsightResultWithheld(d: InsightResult | null | undefined): boolean {
  if (!d || !d.columns || !d.rows || d.rows.length === 0) return false;
  const u = d.columns.indexOf("unread_cells");
  const n = d.columns.indexOf("row_count");
  if (u >= 0 && n >= 0) {
    const allUnread = d.rows.every((r) => {
      const unread = Number(r[u]);
      const count = Number(r[n]);
      return Number.isFinite(unread) && Number.isFinite(count) && count > 0 && unread === count;
    });
    if (allUnread) return true;
  }
  const vi = d.columns.indexOf("value");
  if (vi >= 0 && d.rows.every((r) => r[vi] == null)) return true;
  return false;
}

export interface RoleCanvasOptions {
  homeFit?: { basis: string; measures?: string[] | null } | null;
  withheldIds?: ReadonlySet<string>;
}

export function roleCanvasIds(
  roles: readonly string[] | undefined,
  items: readonly InsightInfo[],
  max = DEFAULT_CANVAS_TILES,
  opts?: RoleCanvasOptions,
): string[] {
  const withheld = opts?.withheldIds;
  const homeFit = opts?.homeFit;
  const financeWithheld = Boolean(
    withheld && (withheld.has("measure_revenue") || withheld.has("measure_gross_margin")),
  );
  const nonFinanceWork = homeFit?.basis === "work" || financeWithheld;

  const isAllowed = (id: string) => {
    if (withheld?.has(id)) return false;
    if (nonFinanceWork && FINANCE_STARTER_IDS.has(id)) return false;
    return true;
  };

  const readableItems = items.filter((it) => isAllowed(it.id));
  const pool = readableItems.length > 0 ? readableItems : items;
  const have = new Set(pool.map((i) => i.id));

  const out: string[] = [];
  const add = (id: string) => {
    if (out.length >= max || out.includes(id) || !have.has(id)) return;
    out.push(id);
  };

  // 1. Server-scoped work measures for the active viewer (covers both signed-in and View-As personas).
  if (homeFit?.basis === "work" && homeFit.measures?.length) {
    for (const id of homeFit.measures) add(id);
  }

  // 2. Department starter tiles from explicit work roles when available.
  const r = (roles ?? []).map((x) => x.toLowerCase());
  const pick = ROLE_CANVAS.find((p) => r.some((x) => p.re.test(x)));
  if (pick) {
    for (const id of pick.ids) add(id);
  }

  // 3. Fill remaining slots from the readable (non-withheld, permission-appropriate) pool.
  for (const id of pickDefaultCanvasIds(pool, max)) add(id);
  return out.slice(0, max);
}
