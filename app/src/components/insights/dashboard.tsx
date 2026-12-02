"use client";

import { orderAndFillMonths } from "@/lib/time-axis";
import {
  ArrowDown,
  ArrowUp,
  BarChart3,
  Bell,
  BookOpen,
  Check,
  ChevronDown,
  Clock,
  Code2,
  Download,
  EyeOff,
  FileSpreadsheet,
  GitBranch,
  GripVertical,
  HelpCircle,
  Layers,
  LayoutGrid,
  MessageSquare,
  MoreHorizontal,
  Network,
  Plus,
  RotateCcw,
  RotateCw,
  Search,
  Pin,
  Sparkles,
  Table2,
  TrendingDown,
  ArrowUpRight,
  TrendingUp,
  X,
} from "@/lib/icons";
import dynamic from "next/dynamic";
import Link from "next/link";
import { createContext, memo, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "@/components/auth";
import { isOpsReader } from "@/components/shell-access";
import { CombinedTotal } from "@/components/insights/combined-total";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { createPortal } from "react-dom";
import { AnswerCharts, ChartSaves } from "@/components/answer-chart";
import { saveCsv, saveExcel } from "@/components/charts/export";
import { cn } from "@/lib/cn";
import { DefinitionLines, definitionMeta } from "@/components/definition-lines";
import { ShowWork } from "@/components/query-work";
import { LoadProblem } from "@/components/ui/notice";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import type { CreateInsightLayout } from "@/components/insights/create-insight-modal";
import type { ResearchMode } from "@/components/insights/deep-research";
import { SqlLineageInspector } from "@/components/insights/sql-lineage";
import { TileFollowUpBar } from "@/components/insights/tile-follow-up";
import {
  GenieOneBar,
  loadGenieMode,
  saveGenieMode,
  type GenieMode,
} from "@/components/insights/genie-one-bar";
import {
  BenchmarkCompareStrip,
  DualCurrencyBadge,
  EmptyChartNotice,
  GlassBoxInspector,
  MeasureChecksContext,
  TrustFaceLine,
  excludedNotes,
  buildDrillDownAskHref,
  computeDualCurrencyDisplay,
  detectTileCurrency,
} from "@/components/insights/glass-box-inspector";
import {
  consumeInsightsPort,
  insightTilePortPayload,
  portToAsk,
  type InsightsPortPayload,
} from "@/lib/ask-port";

import { hoverPrefetchProps } from "@/lib/prefetch";

/** Whether this reader sees the builder's tools (accuracy checks, definitions with their SQL,
 *  alerts): the owner and the Team readers. Everyone else sees charts and plain explanations
 *  (pilot 12-02: SQL, lineage and measure jargon were the first thing a buyer saw). */
const AdvancedCtx = createContext(false);
const useAdvanced = () => useContext(AdvancedCtx);

const GENIE_SESSION_RULE_KEY = "plx.genie.session.instruction.v1";

function readStoredSessionInstruction(): string {
  if (typeof window === "undefined") return "";
  try {
    return window.sessionStorage.getItem(GENIE_SESSION_RULE_KEY) ?? "";
  } catch {
    return "";
  }
}

const loadExcelExportButton = () => import("@/components/excel-export-button");
const loadDeepResearchPanel = () => import("@/components/insights/deep-research");
const loadGenieKnowledgeDrawer = () => import("@/components/insights/genie-knowledge-drawer");
const loadInsightsAsk = () => import("@/components/insights/ask-here");
const loadWhyDidItChange = () => import("@/components/insights/why");
const loadBenchmarksPanel = () => import("@/components/insights/benchmarks-panel");
const loadCreateInsightModal = () => import("@/components/insights/create-insight-modal");
const loadCreateTriggerModal = () => import("@/components/insights/create-trigger-modal");
const loadMonitorsAndBriefsPanel = () => import("@/components/insights/genie-panel");
const loadInsightNewsList = () => import("@/components/insights/news");
const loadOntologyAndMeasuresPanel = () => import("@/components/insights/ontology-map");
const loadWidgetLibraryDrawer = () => import("@/components/insights/widget-library-drawer");
const loadDecisionBotPanel = () => import("@/components/companion/decision-bot-panel");

const ExcelExportButton = dynamic(() => loadExcelExportButton().then((m) => m.ExcelExportButton));
const DeepResearchPanel = dynamic(() => loadDeepResearchPanel().then((m) => m.DeepResearchPanel));
const GenieKnowledgeDrawer = dynamic(() => loadGenieKnowledgeDrawer().then((m) => m.GenieKnowledgeDrawer));

const InsightsAsk = dynamic(() => loadInsightsAsk().then((m) => m.InsightsAsk));
const WhyDidItChange = dynamic(() => loadWhyDidItChange().then((m) => m.WhyDidItChange));
const BenchmarksPanel = dynamic(() => loadBenchmarksPanel().then((m) => m.BenchmarksPanel));
const CreateInsightModal = dynamic(() => loadCreateInsightModal().then((m) => m.CreateInsightModal));
const CreateTriggerModal = dynamic(() => loadCreateTriggerModal().then((m) => m.CreateTriggerModal));
const MonitorsAndBriefsPanel = dynamic(() => loadMonitorsAndBriefsPanel().then((m) => m.MonitorsAndBriefsPanel));
const InsightNewsList = dynamic(() => loadInsightNewsList().then((m) => m.InsightNewsList));
const OntologyAndMeasuresPanel = dynamic(() => loadOntologyAndMeasuresPanel().then((m) => m.OntologyAndMeasuresPanel));
const WidgetLibraryDrawer = dynamic(() => loadWidgetLibraryDrawer().then((m) => m.WidgetLibraryDrawer));
const DecisionBotPanel = dynamic(() => loadDecisionBotPanel().then((m) => m.DecisionBotPanel));
import {
  BENTO_CHART_BOX,
  BENTO_COL_SPAN,
  BENTO_HEIGHT_BOX,
  BENTO_HEIGHT_OPTIONS,
  BENTO_SIZE_COLS,
  BENTO_SIZE_OPTIONS,
  DEFAULT_CANVAS_TILES,
  EMPTY_BENTO_STATE,
  STARTER_CANVAS_PRESETS,
  applyBentoOrder,
  applyChartKindOverride,
  balanceCanvasSizes,
  clearBentoState,
  compatibleChartKinds,
  defaultTileSize,
  extractKpiSummary,
  formatResizeBadge,
  isBentoCustomized,
  isPercentageMetric,
  loadBentoState,
  moveIdStep,
  normalizeInsightDomain,
  pickDefaultCanvasIds,
  roleCanvasIds,
  reorderIds,
  rowsToDrawnChart,
  saveBentoState,
  snapColsToBentoSize,
  snapHeightDeltaToBentoHeight,
  type BentoHeight,
  type BentoSize,
  type BentoState,
  type KpiSummary,
  type TileChartKind,
} from "@/components/insights/bento-layout";
import { ChartSkeleton } from "@/components/charts/chart-skeleton";
import { Pending } from "@/components/ui/skeleton";
import { deleteInsight, getInsight, proposeMeasureCandidate, readInsightFiltered, setInsightSchedule } from "@/lib/api";
import { pinToHome } from "@/lib/home-pins";
import { ApiError, noticeKind, plainError, tileError } from "@/lib/errors";
import { ago, formatDate, isBeforeToday } from "@/lib/format";
import { full, human } from "@/components/charts/scale";
import type { InsightInfo, InsightList, InsightResult } from "@/lib/types";
import { useGlass } from "@/app/(w)/glass";

const quiet = "h-7 rounded-md border border-border px-2.5 text-[12.5px] font-medium text-fg transition-[background-color,border-color,color] duration-150 ease-[cubic-bezier(0.2,0,0,1)] hover:border-control hover:bg-hover active:bg-surface-2 cursor-pointer disabled:cursor-default disabled:opacity-50 disabled:hover:bg-transparent";

export const TOP = 8;
type Drawn = NonNullable<InsightResult["drawn"]>;

/** Pure: total plotted items across a single-panel or multi-panel chart (never 0 when panels hold labels). */
export function chartPointCount(chart: Drawn, fallbackRows = 0): number {
  if (chart?.panels?.length) {
    const panelTotal = chart.panels.reduce((sum, p) => sum + (p.labels?.length ?? 0), 0);
    if (panelTotal > 0) return panelTotal;
  }
  const labels = chart?.labels ?? [];
  if (labels.length > 0) return labels.length;
  return chart?.rows ?? fallbackRows;
}

const CURRENCY_FACET = /(^|_)(currency|currency_code|ccy)$/i;

/** True when the chart's names run along time (months, weeks, dates): its newest end is the one that matters. */
function timeAxis(chart: Drawn): boolean {
  const labels = chart?.labels ?? chart?.panels?.[0]?.labels ?? [];
  return !!(chart as Drawn & { trend?: boolean })?.trend || /(^|_)(date|day|week|month|quarter|year|period)s?$/i.test(String((chart as Drawn & { x?: string })?.x ?? ""))
    || (labels.length > 0 && labels.every((l) => /^\d{4}-\d{2}(-\d{2})?/.test(String(l))));
}

/** Pure: a chart cut to `n` names (bars, lines and their series alike): its first n, or along
 * time its latest n, so the plot always ends in the period its headline reports; a chart with no
 * more names than that, or of a kind with no names along an axis, as it is. */
export function topOf(chart: Drawn, n = TOP): Drawn {
  if (!chart || !["bar", "line", "area", "combo", "stacked_bar"].includes(chart.kind)) return chart;
  const cut = <T,>(xs: T[]) => (timeAxis(chart) ? xs.slice(-n) : xs.slice(0, n));
  if (chart.panels?.length) {
    if (!["bar", "stacked_bar"].includes(chart.kind)) return chart;
    const needsCut = chart.panels.some((p) => (p.labels?.length ?? 0) > n);
    if (!needsCut) return chart;
    return {
      ...chart,
      panels: chart.panels.map((p) =>
        (p.labels?.length ?? 0) <= n
          ? p
          : {
              ...p,
              labels: cut(p.labels ?? []),
              series: (p.series ?? []).map((s) => ({ ...s, values: cut(s.values ?? []) })),
            },
      ),
    };
  }
  const labels = chart.labels ?? [];
  if (labels.length <= n) return chart;
  return {
    ...chart,
    labels: cut(labels),
    series: (chart.series ?? []).map((s) => ({ ...s, values: cut(s.values ?? []) })),
  };
}

/** What to type into Ask about a tile: its title as a question the reader can edit. */
export function askAbout(title: string): string {
  return `About the Insights chart "${title}": what changed lately, and why?`;
}

/** Re-export canonical domain normalizer for callers importing from dashboard.tsx. */
export { normalizeInsightDomain };

const DOMAIN_ORDER = [
  "Pinned by you",
  "Finance",
  "Sales",
  "Purchasing",
  "Operations",
  "Quality",
  "Customers",
  "Team",
];

function groupKey(i: InsightInfo): string {
  return i.saved ? "Pinned by you" : i.group || "Other";
}

/** Pure: the dashboard's groups in the order they first appear, each with its insights. */
export function grouped(items: InsightInfo[]): [string, InsightInfo[]][] {
  const out = new Map<string, InsightInfo[]>();
  for (const it of items) {
    const key = it.saved ? "Pinned by you" : it.group || "Other";
    out.set(key, [...(out.get(key) ?? []), it]);
  }
  return [...out.entries()];
}

/** Pure: the ids in the order shown after `id` moves one place up (-1) or down (1) among the
 * charts of its own group; the same order when it cannot move. */
export function moved(items: InsightInfo[], id: string, dir: -1 | 1): string[] {
  const ids = items.map((i) => i.id);
  const me = items.find((i) => i.id === id);
  if (!me) return ids;
  const key = (i: InsightInfo) => (i.saved ? "Pinned by you" : i.group || "Other");
  const mates = items.filter((i) => key(i) === key(me)).map((i) => i.id);
  const swap = mates[mates.indexOf(id) + dir];
  if (swap === undefined) return ids;
  const a = ids.indexOf(id), b = ids.indexOf(swap);
  [ids[a], ids[b]] = [ids[b], ids[a]];
  return ids;
}

/** Pure: the ids in the order shown after `from` is dropped on `to`, both of one group: it
 * takes the place of `to`, the others making room; the same order for another group or an unknown id. */
export function placed(items: InsightInfo[], from: string, to: string): string[] {
  const ids = items.map((i) => i.id);
  const a = items.find((i) => i.id === from), b = items.find((i) => i.id === to);
  if (!a || !b || from === to || groupKey(a) !== groupKey(b)) return ids;
  const rest = ids.filter((x) => x !== from);
  rest.splice(ids.indexOf(to), 0, from);
  return rest;
}

const PEOPLE = new Set(["person", "who", "busiest_person"]);

/** Pure: one cell as people read it. */
export function cellText(cell: string | null | undefined, column: string, row: readonly (string | null)[], columns: readonly string[]): string {
  if (cell === null || cell === undefined) return "";
  const trimmed = cell.trim();
  const mo = /^(\d{4})-(\d{2})-01$/.exec(trimmed);
  if (mo && /month|period/i.test(column)) return `${["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][Number(mo[2]) - 1]} ${mo[1]}`;
  if (/^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/.test(trimmed)) {
    const nice = formatDate(trimmed);
    if (nice && nice !== trimmed) return nice;
  }
  if (/^-?\d+\.\d+$/.test(trimmed)) {
    const n = Number(trimmed);
    if (!Number.isFinite(n)) return cell;
    const code = row[columns.indexOf(`${column}_currency`)];
    const hasCurrencyCode = /^[A-Z]{3}$/.test(code ?? "");
    const isNonMoneySuffix = /(?:^|_)(pct|percent|days?|count|rate|ratio|hours?|qty|quantity|score|index|age|rank)$/i.test(column);
    const isMoneyCol =
      hasCurrencyCode ||
      (!isNonMoneySuffix &&
        /(^|_)(value|amount|total|revenue|cost|price|balance|owed|spend|overdue|past_due|due|receivable|payable|invoiced|margin|profit|credit|debit|current|bucket|ar|ap)(_|$)/i.test(column));
    if (isMoneyCol) {
      const formatted = n.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
      return hasCurrencyCode ? `${formatted} ${code}` : formatted;
    }
    return full(n, null);
  }
  return cell;
}

/** Long decimals in a sentence (sums the server wrote out in full) rounded to cents. */
export function tidyNumbers(text: string): string {
  return text.replace(/-?\d[\d,]*\.\d{3,}/g, (m) => { const n = Number(m.replace(/,/g, "")); return Number.isFinite(n) ? n.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : m; });
}

/** A measure the server returned as rows (value, maybe month and currency) and did not draw: as
 *  a headline figure when it is one row per currency, else as a trend of its main currency by
 *  month (other currencies are never summed onto the same axis). */
/** The default canvas's mix: these counts keep their filled trend beside the bars. */
const CANVAS_TREND = new Set(["measure_orders_booked"]);
/** A count over months reads as bars (one bar per month); money over time keeps its trend line. */
function countBars<T extends { kind: string; labels: unknown[]; currency?: string | null; series?: unknown[] }>(d: T, id?: string): T {
  if ((id && CANVAS_TREND.has(id)) || !["line", "area"].includes(d.kind) || d.currency || (d.series?.length ?? 1) > 1 || /\b(CAD|USD|EUR|GBP)\b|\$/.test(JSON.stringify(d.series ?? []))) return d;
  return d.labels.length >= 3 && d.labels.every((l) => /^\d{4}-\d{2}/.test(String(l))) ? { ...d, kind: "bar" } : d;
}

function formatCompactCurrency(v: number, cur: string | null): string {
  const sign = v < 0 ? "-" : "";
  const a = Math.abs(v);
  let body: string;
  if (a >= 1e9) body = `${(a / 1e9).toFixed(2)}B`;
  else if (a >= 1e6) body = `${(a / 1e6).toFixed(2)}M`;
  else if (a >= 1e4) body = `${Math.round(a / 1e3)}k`;
  else if (a >= 1e3) body = `${Number((a / 1e3).toFixed(1))}k`;
  else body = a.toLocaleString("en-CA", { maximumFractionDigits: 0 });
  if (cur) return `${cur} ${sign}$${body}`;
  return `${sign}${body}`;
}

export function measureView(item: InsightInfo, data: InsightResult): { kind: "kpi"; kpi: KpiSummary } | { kind: "chart"; drawn: Drawn; kpi?: KpiSummary } | null {
  const cols = data.columns ?? [], rows = data.rows ?? [];
  const vi = cols.indexOf("value");
  if (vi < 0 || rows.length === 0) return null;
  const mi = cols.indexOf("month"), ci = cols.findIndex((c) => /(^|_)currency$/.test(c));
  const num = (v: unknown) => (typeof v === "string" && /^-?\d+(\.\d+)?$/.test(v.trim()) ? Number(v) : null);
  const formatVal = (n: number, cur: string | null) => {
    if (cur) return `${n.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${cur}`;
    const isPct = isPercentageMetric(item, "value", null);
    const text = n.toLocaleString("en-CA", { maximumFractionDigits: Math.abs(n) < 10 ? 2 : 1 });
    return isPct ? `${text}%` : text;
  };
  if (mi < 0) {
    const parts = rows
      .map((r) => ({ v: num(r[vi]), cur: ci >= 0 ? (r[ci] ?? null) : null }))
      .filter((x): x is { v: number; cur: string | null } => x.v !== null && (ci < 0 || Boolean(x.cur) || x.v !== 0));
    if (!parts.length) return null;
    parts.sort((a, b) => Math.abs(b.v) - Math.abs(a.v));
    return { kind: "kpi", kpi: { headline: parts.map((p) => formatVal(p.v, p.cur)).join("  ·  "), rawValue: parts[0].v, label: "Right now", deltaPct: null, deltaLabel: null, positive: null, sparkline: [], sparkLabels: [], currency: parts[0].cur, kind: "kpi" } };
  }
  const by = new Map<string, Map<string, number>>();
  for (const r of rows) {
    const v = num(r[vi]);
    const m = String(r[mi] ?? "");
    if (v === null || !/^\d{4}-\d{2}/.test(m)) continue;
    const cur = ci >= 0 ? String(r[ci] ?? "").trim().toUpperCase() : "";
    if (ci >= 0 && !cur) continue;
    const k = by.get(cur) ?? new Map();
    k.set(m.slice(0, 7), (k.get(m.slice(0, 7)) ?? 0) + v);
    by.set(cur, k);
  }
  const entries = [...by.entries()]
    .map(([cur, pts]) => ({
      cur,
      pts,
      total: [...pts.values()].reduce((x, y) => x + y, 0),
      absTotal: [...pts.values()].reduce((x, y) => x + Math.abs(y), 0),
    }))
    .filter((e) => e.absTotal > 0)
    .sort((a, b) => b.absTotal - a.absTotal);
  if (!entries.length) return null;

  const allLabels = [...new Set(entries.flatMap((e) => [...e.pts.keys()]))].sort();
  if (allLabels.length < 2) return null;

  const latestKey = allLabels[allLabels.length - 1];
  const latestMonth = monthWords(`${latestKey}-01`);
  const latestTag = latestMonth
    ? (latestMonth.running ? `So far in ${latestMonth.name}` : latestMonth.name)
    : latestKey;
  const compactLatestTag = latestMonth
    ? (latestMonth.running ? `${latestMonth.shortName} MTD` : latestMonth.shortName)
    : latestKey;

  if (entries.length >= 2) {
    const headline = entries.map((e) => formatCompactCurrency(e.total, e.cur || null)).join(" · ");
    const latestBreakdown = entries
      .map((e) => {
        const v = e.pts.get(latestKey);
        return v !== undefined ? formatCompactCurrency(v, e.cur || null) : null;
      })
      .filter(Boolean)
      .join(" · ");
    const kpi: KpiSummary = {
      headline,
      rawValue: entries[0].total,
      label: latestBreakdown ? `${compactLatestTag}: ${latestBreakdown}` : "Last 12 months",
      deltaPct: null,
      deltaLabel: null,
      positive: null,
      sparkline: [],
      sparkLabels: [],
      currency: null,
      kind: "series",
    };
    const panels = entries.map((e) => {
      const pLabels = [...e.pts.keys()].sort();
      const t = orderAndFillMonths(pLabels, [{ name: "value", values: pLabels.map((l) => e.pts.get(l) ?? null) }]);
      return { title: e.cur || "Total", labels: t.labels, series: t.series };
    });
    return {
      kind: "chart",
      kpi,
      drawn: {
        kind: "line",
        title: item.title,
        x: "month",
        labels: [],
        series: [],
        panels,
        currency: null,
        open_period: latestMonth?.running ? latestKey : null,
        spec: { kind: "line", x: "month", y: ["value"], facet: cols[ci] || "currency" },
      } as unknown as Drawn,
    };
  }

  const only = entries[0];
  const sortedLabels = [...only.pts.keys()].sort();
  if (sortedLabels.length < 2) return null;
  const timed = orderAndFillMonths(sortedLabels, [{ name: "value", values: sortedLabels.map((l) => only.pts.get(l) ?? null) }]);
  const labels = timed.labels;
  const latestVal = only.pts.get(latestKey) ?? 0;
  const kpi: KpiSummary = {
    headline: only.cur ? formatCompactCurrency(only.total, only.cur) : only.total.toLocaleString("en-CA", { maximumFractionDigits: 1 }),
    rawValue: only.total,
    label: `Last 12 months · ${latestTag}: ${only.cur ? formatCompactCurrency(latestVal, only.cur) : latestVal.toLocaleString("en-CA", { maximumFractionDigits: 1 })}`,
    deltaPct: null,
    deltaLabel: null,
    positive: null,
    sparkline: labels.map((l) => only.pts.get(l) ?? 0),
    sparkLabels: labels,
    currency: only.cur || null,
    kind: "series",
  };
  return {
    kind: "chart",
    kpi,
    drawn: {
      kind: "line",
      title: item.title,
      x: "month",
      labels,
      series: [{ name: only.cur ? `${human("value")} (${only.cur})` : human("value"), values: timed.series[0].values }],
      currency: only.cur || null,
      open_period: latestMonth?.running ? latestKey : null,
    } as unknown as Drawn,
  };
}

/** Polish specific built-in charts so bar ordering, series labels, and comparisons always match the title. */
function polishTileChart(item: InsightInfo, data: InsightResult | null, drawn: Drawn | null): Drawn | null {
  if (!drawn || !data) return drawn;
  const cols = data.columns ?? [];
  const rows = data.rows ?? [];
  const toNum = (v: string | null | undefined): number | null => {
    if (v === null || v === undefined) return null;
    const s = v.trim();
    if (!s || !/^-?\d+(?:\.\d+)?$/.test(s)) return null;
    const n = Number(s);
    return Number.isFinite(n) ? n : null;
  };

  // Supplier lead time: sort descending by median days, and include prior-12m comparison bars when present
  if (item.id === "supplier_lead_time" && drawn.kind === "bar" && !drawn.panels?.length) {
    const supIdx = cols.indexOf("supplier");
    const medIdx = cols.indexOf("median_days");
    const prevIdx = cols.indexOf("median_days_before");
    if (supIdx >= 0 && medIdx >= 0 && rows.length > 0) {
      const parsed = rows
        .map((r) => ({
          supplier: (r[supIdx] ?? "").trim(),
          recent: toNum(r[medIdx]),
          before: prevIdx >= 0 ? toNum(r[prevIdx]) : null,
        }))
        .filter((x) => x.supplier && x.recent !== null)
        .sort((a, b) => (b.recent ?? 0) - (a.recent ?? 0));
      if (parsed.length > 0) {
        const hasBefore = parsed.some((x) => x.before !== null);
        return {
          ...drawn,
          labels: parsed.map((x) => x.supplier),
          series: hasBefore
            ? [
                { name: "Last 12 months (days)", values: parsed.map((x) => x.recent) },
                { name: "Prior 12 months (days)", values: parsed.map((x) => x.before) },
              ]
            : [{ name: "Median days (last 12m)", values: parsed.map((x) => x.recent) }],
        };
      }
    }
  }

  // Finished goods open orders vs stock on hand: plot Open orders vs Stock on hand side-by-side (never bare "Short by")
  if (item.id === "stock_vs_open_orders" && drawn.kind === "bar" && !drawn.panels?.length) {
    const itemIdx = cols.indexOf("item");
    const openIdx = cols.indexOf("open_order_pieces");
    const handIdx = cols.indexOf("on_hand");
    const shortIdx = cols.indexOf("short_by");
    if (itemIdx >= 0 && openIdx >= 0 && handIdx >= 0 && rows.length > 0) {
      const parsed = rows
        .map((r) => ({
          item: (r[itemIdx] ?? "").trim(),
          open: toNum(r[openIdx]),
          hand: toNum(r[handIdx]),
          short: shortIdx >= 0 ? toNum(r[shortIdx]) : null,
        }))
        .filter((x) => x.item && !x.item.startsWith("(not mapped)") && (x.open !== null || x.hand !== null))
        .sort((a, b) => (b.short ?? ((b.open ?? 0) - (b.hand ?? 0))) - (a.short ?? ((a.open ?? 0) - (a.hand ?? 0))));
      if (parsed.length > 0) {
        return {
          ...drawn,
          labels: parsed.map((x) => x.item),
          series: [
            { name: "Open orders (pcs)", values: parsed.map((x) => x.open) },
            { name: "Stock on hand (pcs)", values: parsed.map((x) => x.hand) },
          ],
        };
      }
    }
  }

  // Multi-currency faceted charts: never let panel 0's currency suffix (e.g. "Value (CAD)")
  // leak as a shared legend subtitle above the USD panel; each facet panel already labels its own currency.
  if (drawn.panels && drawn.panels.length >= 2) {
    const isCcyFacet =
      CURRENCY_FACET.test(drawn.spec?.facet ?? "") ||
      drawn.panels.every((p) => /^[A-Z]{3}$/.test((p.title ?? "").trim()));
    if (isCcyFacet) {
      const needsStrip = drawn.panels.some((p) =>
        p.series.length === 1 && /\s*\([A-Z]{3}\)\s*$/.test(p.series[0].name),
      );
      if (needsStrip) {
        return {
          ...drawn,
          panels: drawn.panels.map((p) => ({
            ...p,
            series: p.series.map((s) => ({
              ...s,
              name: s.name.replace(/\s*\([A-Z]{3}\)\s*$/, "").trim() || "value",
            })),
          })),
        };
      }
    }
  }

  return drawn;
}

const COLUMN_LABEL_OVERRIDES: Record<string, string> = {
  pos_received: "POs received",
  median_days: "Median days",
  median_days_before: "Prior 12m median (days)",
  slowest_tenth_days: "90th percentile (days)",
  drift_days: "Change (days)",
  received_before_ordered: "Received before PO",
  short_by: "Shortfall (pcs)",
  open_order_pieces: "Open orders (pcs)",
  on_hand: "Stock on hand (pcs)",
  lead_time_days: "Lead time (days)",
};

function humanColumn(col: string): string {
  const key = col.trim().toLowerCase();
  if (COLUMN_LABEL_OVERRIDES[key]) return COLUMN_LABEL_OVERRIDES[key];
  return human(col).replace(/\bPos\b/g, "POs").replace(/\bPo\b/g, "PO");
}

function isNegativeRiskTile(item: InsightInfo, data?: InsightResult | null): boolean {
  if (/loss_below_cost|cost_looks_wrong|batches_rejected|batch_reject_rate|customers_lost/i.test(item.id)) {
    return true;
  }
  const vals = [
    ...(data?.drawn?.series ?? []).flatMap((s) => s.values),
    ...(data?.drawn?.panels ?? []).flatMap((p) => p.series.flatMap((s) => s.values)),
  ].filter((v): v is number => typeof v === "number" && Number.isFinite(v));
  return vals.length > 0 && vals.every((v) => v <= 0) && vals.some((v) => v < 0);
}

/** Compact interactive SVG sparkline / mini-bar chart for Executive KPI Bento cards. */
function KpiSparkline({
  values,
  sparkLabels,
  currency,
  positive,
  label,
}: {
  values: number[];
  sparkLabels?: string[];
  currency?: string | null;
  positive: boolean | null;
  label: string;
}) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  if (values.length === 0) return null;
  const w = 136;
  const h = 38;
  const min = Math.min(...values);
  const max = Math.max(...values);
  const span = max - min || 1;
  const strokeColor = positive === false ? "var(--late)" : positive === true ? "var(--ok)" : "var(--accent)";
  const hoveredVal = hoverIdx !== null ? values[hoverIdx] : null;
  const hoveredLbl = hoverIdx !== null ? sparkLabels?.[hoverIdx] : null;

  if (values.length < 2) return null;

  if (values.length <= 6) {
    const barW = Math.max(8, Math.floor((w - 8) / values.length) - 4);
    const gap = Math.floor((w - barW * values.length) / Math.max(1, values.length - 1));
    return (
      <div className="relative shrink-0" onMouseLeave={() => setHoverIdx(null)}>
        {hoveredVal !== null && (
          <div className="pointer-events-none absolute -top-6 right-0 z-10 whitespace-nowrap rounded border border-border-strong bg-raised px-1.5 py-0.5 text-[10.5px] font-medium text-fg shadow-sm tabular-nums">
            {hoveredLbl ? `${hoveredLbl}: ` : ""}
            {full(hoveredVal, currency)}
          </div>
        )}
        <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} className="shrink-0" role="img" aria-label={label} data-draw="in">
          {values.map((v, i) => {
            const barH = Math.max(4, Math.round(((v - min) / span) * (h - 8)) + 4);
            const x = i * (barW + gap);
            const isActive = hoverIdx === i || (hoverIdx === null && i === values.length - 1);
            return (
              <rect
                key={i}
                x={x}
                y={h - barH}
                width={barW}
                height={barH}
                rx={2.5}
                fill={strokeColor}
                fillOpacity={isActive ? 0.95 : 0.35}
                data-active={hoverIdx === i ? "true" : undefined}
                style={{ "--chart-delay": `${Math.min(i * 22, 160)}ms` } as React.CSSProperties}
                className="chart-bar cursor-pointer"
                onMouseEnter={() => setHoverIdx(i)}
              />
            );
          })}
        </svg>
      </div>
    );
  }

  const coords = values.map((v, i) => ({
    x: 4 + (i / (values.length - 1)) * (w - 8),
    y: h - 4 - ((v - min) / span) * (h - 8),
  }));
  const pts = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`);
  const activeIdx = hoverIdx ?? values.length - 1;
  const activePt = coords[activeIdx];
  return (
    <div className="relative shrink-0" onMouseLeave={() => setHoverIdx(null)}>
      {hoveredVal !== null && (
        <div className="pointer-events-none absolute -top-6 right-0 z-10 whitespace-nowrap rounded border border-border-strong bg-raised px-1.5 py-0.5 text-[10.5px] font-medium text-fg shadow-sm tabular-nums">
          {hoveredLbl ? `${hoveredLbl}: ` : ""}
          {full(hoveredVal, currency)}
        </div>
      )}
      <svg width={w} height={h} viewBox={`0 0 ${w} ${h}`} className="shrink-0" role="img" aria-label={label} data-draw="in">
        <polyline
          className="chart-spark-line"
          pathLength={1}
          fill="none"
          stroke={strokeColor}
          strokeWidth={2}
          strokeLinecap="round"
          strokeLinejoin="round"
          points={pts.join(" ")}
        />
        {hoverIdx !== null && (
          <circle cx={activePt.x} cy={activePt.y} r={6} fill="none" stroke={strokeColor} strokeOpacity={0.32} strokeWidth={2.5} className="chart-hover-ring pointer-events-none" />
        )}
        <circle cx={activePt.x} cy={activePt.y} r={3.2} fill={strokeColor} />
        {coords.map((c, i) => (
          <rect
            key={i}
            x={Math.max(0, c.x - w / (values.length * 2))}
            y={0}
            width={Math.max(6, w / values.length)}
            height={h}
            fill="transparent"
            className="cursor-pointer"
            onMouseEnter={() => setHoverIdx(i)}
          />
        ))}
      </svg>
    </div>
  );
}

/** Sleek Executive KPI summary body for 4-col KPI tiles and compact single-number measures. */
/** "2026-11-01" or "2026-11" as people say it ("November" / "Nov"), and whether that month is still running. */
function monthWords(s?: string | null): { name: string; shortName: string; year: string; running: boolean } | null {
  const m = /^(\d{4})-(\d{2})(?:-01)?$/.exec((s ?? "").trim());
  if (!m) return null;
  const dt = new Date(`${m[1]}-${m[2]}-01T00:00:00Z`);
  const name = new Intl.DateTimeFormat("en-CA", { month: "long", timeZone: "UTC" }).format(dt);
  const shortName = new Intl.DateTimeFormat("en-CA", { month: "short", timeZone: "UTC" }).format(dt);
  const cur = new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", timeZone: "America/Toronto" }).format(new Date()).slice(0, 7);
  return { name, shortName, year: m[1], running: `${m[1]}-${m[2]}` === cur };
}
/** The part of the company an Insights group or measure owner belongs to, for its hue. */
function toneOfGroup(g?: string | null): string {
  const s = (g ?? "").toLowerCase();
  return /financ|receiv|payab|revenue|margin/.test(s) ? "finance" : /purchas|supplier/.test(s) ? "purchasing" : /qa|qc|quality/.test(s) ? "quality" : /sales|customer/.test(s) ? "sales" : /operation|production|stock|batch|warehouse/.test(s) ? "production" : /team|people|org|leader|decision|waiting/.test(s) ? "team" : "insights";
}

function KpiCardBody({ kpi, title, compact = false }: { kpi: KpiSummary; title: string; compact?: boolean }) {
  // a month still running is never set against a finished one as a percentage (it always reads as
  // a fall); it says "so far" and gives last month's figure instead
  const now = monthWords(kpi.label);
  const before = monthWords(kpi.sparkLabels?.at(-2));
  const prevVal = kpi.sparkline?.at(-2);
  const running = !!now?.running;
  const words = now
    ? running
      ? `So far in ${now.name}${before && prevVal != null ? ` · ${before.name} ${prevVal.toLocaleString("en-CA", { maximumFractionDigits: 0 })}${kpi.currency ? ` ${kpi.currency}` : ""}` : ""}`
      : `${now.name}${before ? ` (vs ${before.name})` : ""}`
    : null;
  const deltaText =
    !running && kpi.deltaPct !== null
      ? `${kpi.deltaPct >= 0 ? "+" : ""}${Math.abs(kpi.deltaPct) >= 10 ? Math.round(kpi.deltaPct) : kpi.deltaPct.toFixed(1)}%`
      : null;

  return (
    <div
      className={cn(
        "chart-kpi-enter flex items-end justify-between gap-3",
        compact ? "pb-1" : "py-1.5",
      )}
      data-testid="kpi-bento-summary"
    >
      <div className="min-w-0 space-y-0.5">
        <div className={cn("font-semibold tracking-[-0.025em] text-fg tabular-nums", compact ? "text-[22px] leading-7" : "text-[28px] leading-9")}>
          {kpi.headline}
        </div>
        {kpi.currency && (
          <div className="pt-0.5">
            <DualCurrencyBadge amount={kpi.rawValue} currency={kpi.currency} compact testId="kpi-dual-currency" />
          </div>
        )}
        <div className="flex flex-wrap items-center gap-1.5 text-[12px]">
          {deltaText && (
            <span
              className={cn(
                "inline-flex items-center gap-1 text-[12px] font-medium tabular-nums",
                kpi.positive === false ? "text-late" : "text-ok",
              )}
            >
              {kpi.positive === false ? (
                <TrendingDown className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
              ) : (
                <TrendingUp className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
              )}
              {deltaText}
            </span>
          )}
          <span className="text-muted leading-snug">
            {words ?? (kpi.deltaLabel ? (/[()]/.test(kpi.label + kpi.deltaLabel) ? `${kpi.label} · ${kpi.deltaLabel}` : `${kpi.label} (${kpi.deltaLabel})`) : kpi.label)}
          </span>
        </div>
      </div>
      {!compact && (
        <KpiSparkline
          values={kpi.sparkline}
          sparkLabels={kpi.sparkLabels}
          currency={kpi.currency}
          positive={kpi.positive}
          label={title}
        />
      )}
    </div>
  );
}

/** Side-by-side 2-column KPI grid for multi-currency tiles switched to KPI mode, with explicit MTD caveats. */
function MultiCurrencyKpiGrid({ chart, title }: { chart: Drawn; title: string }) {
  const panels = chart.panels ?? [];
  if (panels.length === 0) return null;
  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2" data-testid="multi-currency-kpi-grid">
      {panels.map((p) => {
        const s = p.series[0];
        const pts: { label: string; value: number }[] = [];
        if (s) {
          for (let i = 0; i < p.labels.length; i++) {
            const v = s.values[i];
            if (typeof v === "number" && Number.isFinite(v)) {
              pts.push({ label: p.labels[i], value: v });
            }
          }
        }
        const latest = pts[pts.length - 1] ?? null;
        const prev = pts.length >= 2 ? pts[pts.length - 2] : null;
        const ccy = /^[A-Z]{3}$/.test((p.title ?? "").trim()) ? p.title.trim() : chart.currency ?? null;
        const nowWord = monthWords(latest?.label);
        const prevWord = monthWords(prev?.label);
        const isMtd = Boolean(nowWord?.running || (latest && chart.open_period && latest.label === chart.open_period));
        const change = latest && prev ? latest.value - prev.value : null;
        const deltaPct = change !== null && prev && prev.value !== 0 ? (change / Math.abs(prev.value)) * 100 : null;
        const deltaPctText =
          deltaPct !== null
            ? `${deltaPct >= 0 ? "+" : "-"}${Math.abs(deltaPct).toFixed(1)}%`
            : null;
        const periodComparison = isMtd
          ? prevWord
            ? `Month-to-date vs full ${prevWord.shortName} ${prevWord.year}`
            : "Month-to-date (partial period)"
          : nowWord && prevWord
            ? `${nowWord.shortName} ${nowWord.year} vs ${prevWord.shortName} ${prevWord.year}`
            : latest && prev
              ? `${latest.label} vs ${prev.label}`
              : null;
        return (
          <div
            key={p.title}
            data-testid={`kpi-panel-${p.title}`}
            className="flex flex-col justify-between gap-2 rounded-lg border border-border/70 bg-surface/35 p-3.5"
          >
            <div className="space-y-1">
              <div className="flex items-center justify-between gap-2">
                <span className="text-[11.5px] font-semibold uppercase tracking-[0.04em] text-muted">
                  {p.title}
                </span>
                {isMtd && (
                  <span className="text-[11px] font-medium text-faint">
                    {nowWord ? `${nowWord.shortName} MTD` : "Month-to-date"}
                  </span>
                )}
              </div>
              <div className="text-[24px] font-semibold leading-8 tracking-[-0.02em] text-fg tabular-nums">
                {latest ? full(latest.value, null) : "–"}
                {ccy && <span className="ml-1.5 text-[13px] font-normal text-muted">{ccy}</span>}
              </div>
              {latest && ccy && (() => {
                const dual = computeDualCurrencyDisplay(latest.value, ccy, { compact: true });
                return dual ? (
                  <div className="text-[11px] text-faint tabular-nums" data-testid={`kpi-panel-dual-${p.title}`}>
                    ~{dual.counterpartFormatted} ({dual.rateLabel})
                  </div>
                ) : null;
              })()}
              {change !== null && (
                <div className="flex flex-wrap items-baseline gap-x-1.5 gap-y-0.5 text-[12px] tabular-nums">
                  <span
                    className={cn(
                      "font-medium",
                      isMtd
                        ? "text-muted"
                        : change > 0
                          ? "text-ok"
                          : change < 0
                            ? "text-late"
                            : "text-muted",
                    )}
                  >
                    {`${change >= 0 ? "▲" : "▼"} ${full(Math.abs(change), null)}`}
                    {deltaPctText ? ` (${deltaPctText})` : ""}
                  </span>
                  {periodComparison && (
                    <span className="text-muted">· {periodComparison}</span>
                  )}
                </div>
              )}
            </div>
            {pts.length >= 2 && (
              <KpiSparkline
                values={pts.slice(-12).map((x) => x.value)}
                sparkLabels={pts.slice(-12).map((x) => x.label)}
                currency={ccy}
                positive={isMtd ? null : deltaPct === null ? null : deltaPct >= 0}
                label={`${title} (${p.title})`}
              />
            )}
          </div>
        );
      })}
    </div>
  );
}

const INTERNAL_TABLE_COLS = new Set(["row_count", "unread_cells"]);

/** A chart whose every amount the reader may not read (each row's unread_cells is its row_count:
 *  the reader's access withholds the cells) says so, instead of drawing an empty table of months
 *  (pilot 12-02: a buyer saw Revenue as 13 months with blank values). unread_cells also counts values never recorded, so the line names both causes. Any row with a readable
 *  cell, or a result without the count, is shown as it came. */
export function sayWithheld(d: InsightResult | null): InsightResult | null {
  if (!d || d.not_measurable || !d.columns || !d.rows || d.rows.length === 0) return d;
  const u = d.columns.indexOf("unread_cells");
  const n = d.columns.indexOf("row_count");
  if (u < 0 || n < 0) return d;
  const all = d.rows.every((r) => {
    const unread = Number(r[u]);
    const count = Number(r[n]);
    return Number.isFinite(unread) && Number.isFinite(count) && count > 0 && unread === count;
  });
  if (!all) return d;
  return { ...d, drawn: null, not_measurable: "No amounts to show here: they're either not shared with your account or not recorded." };
}

/** Interactive sortable & searchable rows table behind a tile, with instant CSV & Excel export. */
function Rows({ data }: { data: InsightResult }) {
  const rawColumns = useMemo(() => data?.columns ?? [], [data?.columns]);
  const rawRows = useMemo(() => data?.rows ?? [], [data?.rows]);
  const visibleColIndices = useMemo(() => {
    const kept = rawColumns
      .map((c, idx) => ({ c, idx }))
      .filter(({ c }) => !INTERNAL_TABLE_COLS.has(c.trim().toLowerCase()))
      .map(({ idx }) => idx);
    return kept.length > 0 ? kept : rawColumns.map((_, idx) => idx);
  }, [rawColumns]);
  const columns = useMemo(
    () => visibleColIndices.map((idx) => rawColumns[idx]),
    [visibleColIndices, rawColumns],
  );
  const rows = useMemo(
    () => rawRows.map((r) => visibleColIndices.map((idx) => r[idx] ?? null)),
    [visibleColIndices, rawRows],
  );
  const [sortCol, setSortCol] = useState<number | null>(null);
  const [sortDir, setSortDir] = useState<"asc" | "desc">("asc");
  const [filterText, setFilterText] = useState("");

  const numericCol = useMemo(
    () =>
      columns.map((_, j) => {
        const filled = rows.map((r) => r[j]).filter((c): c is string => c !== null && c !== undefined && c.trim() !== "");
        return filled.length > 0 && filled.every((c) => /^-?\d+(?:\.\d+)?$/.test(c.trim()));
      }),
    [columns, rows],
  );

  const indexedRows = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    const list = rows
      .map((r, origIdx) => ({ r, origIdx }))
      .filter(({ r }) => (!q ? true : r.some((cell) => (cell ?? "").toLowerCase().includes(q))));
    if (sortCol !== null && sortCol >= 0 && sortCol < columns.length) {
      const isNum = numericCol[sortCol];
      const mult = sortDir === "asc" ? 1 : -1;
      list.sort((a, b) => {
        const av = a.r[sortCol] ?? "";
        const bv = b.r[sortCol] ?? "";
        if (isNum) {
          const an = Number(av);
          const bn = Number(bv);
          const aOk = av.trim() !== "" && Number.isFinite(an);
          const bOk = bv.trim() !== "" && Number.isFinite(bn);
          if (aOk && bOk) return (an - bn) * mult;
          if (aOk) return -1;
          if (bOk) return 1;
        }
        return av.localeCompare(bv, undefined, { numeric: true, sensitivity: "base" }) * mult;
      });
    }
    return list;
  }, [rows, columns.length, filterText, sortCol, sortDir, numericCol]);

  if (rows.length === 0) return <p className="text-[13px] text-muted">No rows you can see right now.</p>;

  const toggleSort = (colIdx: number) => {
    if (sortCol !== colIdx) {
      setSortCol(colIdx);
      setSortDir(numericCol[colIdx] ? "desc" : "asc");
    } else if (sortDir === "desc") {
      setSortDir("asc");
    } else {
      setSortCol(null);
    }
  };

  const activeRows = indexedRows.map((x) => x.r);

  return (
    <div className="chart-table-enter space-y-2" data-testid={`tile-table-${data.id}`}>
      {(rows.length > 5 || columns.length >= 5) && (
        <div className="flex flex-wrap items-center justify-between gap-2">
          {rows.length > 5 ? (
            <label className="relative flex h-7 flex-1 min-w-[160px] max-w-xs items-center rounded-md border border-border bg-bg px-2 text-[12px] focus-within:border-border-strong">
              <Search className="size-3 shrink-0 text-faint" strokeWidth={2} aria-hidden />
              <input
                type="search"
                value={filterText}
                onChange={(e) => setFilterText(e.target.value)}
                placeholder="Filter rows"
                aria-label={`Filter rows in ${data.title}`}
                data-testid={`table-search-${data.id}`}
                className="ml-1.5 min-w-0 flex-1 bg-transparent text-fg outline-none placeholder:text-faint"
              />
              {filterText && (
                <button
                  type="button"
                  onClick={() => setFilterText("")}
                  aria-label="Clear table filter"
                  className="text-faint hover:text-fg cursor-pointer"
                >
                  <X className="size-3" aria-hidden />
                </button>
              )}
            </label>
          ) : (
            <span />
          )}
          <span className="text-[11.5px] text-muted tabular-nums">
            {filterText.trim()
              ? `Showing ${activeRows.length} of ${rows.length} rows`
              : `${rows.length} rows`}
            {columns.length >= 5 ? ` · ${columns.length} columns (scroll →)` : ""}
          </span>
        </div>
      )}
      <div className="min-w-0 max-h-72 max-w-full overflow-x-auto overflow-y-auto overscroll-x-contain rounded-md border border-border/60 [scrollbar-width:thin]">
        <table className="w-full border-collapse text-left text-[12px]">
          <thead className="sticky top-0 z-10 bg-surface text-muted">
            <tr className="border-b border-border">
              {columns.map((c, j) => {
                const isSorted = sortCol === j;
                return (
                  <th
                    key={c}
                    aria-sort={isSorted ? (sortDir === "asc" ? "ascending" : "descending") : "none"}
                    className={cn("px-2 py-1.5 font-medium whitespace-nowrap", numericCol[j] && "text-right")}
                  >
                    <button
                      type="button"
                      onClick={() => toggleSort(j)}
                      data-testid={`table-sort-${data.id}-${c}`}
                      className={cn(
                        "inline-flex items-center gap-1 hover:text-fg cursor-pointer",
                        isSorted && "text-fg",
                        numericCol[j] && "flex-row-reverse",
                      )}
                    >
                      <span>{humanColumn(c)}</span>
                      {isSorted && (
                        sortDir === "asc" ? (
                          <ArrowUp className="size-3 shrink-0 text-accent" strokeWidth={2.2} aria-hidden />
                        ) : (
                          <ArrowDown className="size-3 shrink-0 text-accent" strokeWidth={2.2} aria-hidden />
                        )
                      )}
                    </button>
                  </th>
                );
              })}
            </tr>
          </thead>
          <tbody>
            {indexedRows.length === 0 ? (
              <tr>
                <td colSpan={columns.length} className="px-2 py-4 text-center text-[12px] text-muted">
                  No rows match &ldquo;{filterText.trim()}&rdquo;.
                </td>
              </tr>
            ) : (
              indexedRows.map(({ r, origIdx }) => (
                <tr key={origIdx} className="border-t border-border/60 first:border-t-0 transition-colors hover:bg-hover/40">
                  {r.map((c, j) => (
                    <td key={j} className={cn("px-2 py-1.5 tabular-nums", (numericCol[j] || /^-?\d+\.\d+$/.test(c ?? "")) && "text-right whitespace-nowrap")}>
                      {PEOPLE.has(columns[j]) && c ? <Link href={`/team?person=${encodeURIComponent(data.people?.[origIdx] || c)}`} className="hover:underline">{c}</Link> : cellText(c, columns[j], r, columns)}
                    </td>
                  ))}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
      {data.truncated && <p className="pt-0.5 text-[12px] text-muted">{data.total_rows ? `First ${data.row_count} of ${data.total_rows} rows.` : `Only the first ${data.row_count} rows are shown.`}</p>}
      <div className="flex flex-wrap items-center gap-1.5 pt-1">
        <button
          type="button"
          onClick={() => saveCsv(columns, activeRows, data.title)}
          className="inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-bg px-2 text-[12px] font-medium text-muted hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
          data-testid="csv-export-btn"
        >
          <Download className="size-3 shrink-0" strokeWidth={2} aria-hidden />
          CSV
        </button>
        <ExcelExportButton
          title={data.title}
          className="inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-bg px-2 text-[12px] font-medium text-muted hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer disabled:opacity-50"
          req={() => ({
            title: data.title,
            tables: [{
              title: data.title,
              columns,
              rows: activeRows,
              sql: data.sql,
              as_of: data.as_of,
              total_rows: data.total_rows ?? null,
              truncated: Boolean(data.truncated || (data.total_rows != null && activeRows.length < data.total_rows)),
            }],
          })}
        />
      </div>
    </div>
  );
}

const SCHEDULES: [InsightInfo["schedule"], string][] = [["", "Off"], ["hourly", "Hourly"], ["daily", "Daily"], ["weekly", "Weekly (Mon)"]];
const NOTIFY: [InsightInfo["notify"], string][] = [["new_rows", "When a new row appears"], ["rows", "When it has any rows"], ["crosses", "When a number crosses a line"], ["every_run", "Every time"], ["never", "Never"]];
type Watch = NonNullable<InsightInfo["watch"]>;

/** A saved insight's schedule control. */
export function ScheduleControl({ item, columns = [] }: { item: InsightInfo; columns?: string[] }) {
  const axis = item.chart?.x || null;
  const [now, setNow] = useState({ schedule: item.schedule, notify: item.notify, watch: item.watch ?? null });
  const [line, setLine] = useState<{ column: string; op: Watch["op"]; value: string }>({
    column: item.watch?.column ?? "", op: item.watch?.op ?? "above", value: item.watch ? String(item.watch.value) : "" });
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const save = async (next: { schedule: InsightInfo["schedule"]; notify: InsightInfo["notify"]; watch: Watch | null }) => {
    setBusy(true);
    setProblem(null);
    try {
      const got = await setInsightSchedule(item.id, { schedule: next.schedule, notify: next.notify, watch: next.watch });
      setNow({ schedule: got.schedule, notify: got.notify, watch: got.watch ?? null });
    } catch (e) {
      setProblem(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  const value = Number(line.value);
  const ready = line.column !== "" && line.value.trim() !== "" && Number.isFinite(value);
  const saveLine = () => ready && save({ schedule: now.schedule, notify: "crosses", watch: { column: line.column, op: line.op, value, ...(axis ? { row: "latest" as const, order: axis } : { row: "any" as const }) } });
  const choose = (notify: InsightInfo["notify"]) => {
    if (notify === "crosses") {
      setNow({ ...now, notify });
      if (ready) saveLine();
    } else {
      save({ schedule: now.schedule, notify, watch: null });
    }
  };
  const field = "h-7 rounded-md border border-border bg-bg px-1.5 text-[12px] text-fg dark:bg-surface";
  const numeric = columns.length ? columns : now.watch ? [now.watch.column] : [];
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1.5 text-[12px] text-muted" data-testid={`schedule-${item.id}`}>
      <label className="flex items-center gap-1">
        Check it
        <select className={field} value={now.schedule} disabled={busy} onChange={(e) => save({ schedule: e.target.value as InsightInfo["schedule"], notify: now.notify === "never" && e.target.value ? "new_rows" : now.notify, watch: now.watch })}>
          {SCHEDULES.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
        </select>
      </label>
      {now.schedule && (
        <label className="flex items-center gap-1">
          Tell me on Home
          <select className={field} value={now.notify} disabled={busy} onChange={(e) => choose(e.target.value as InsightInfo["notify"])}>
            {NOTIFY.map(([v, label]) => <option key={v} value={v}>{label}</option>)}
          </select>
        </label>
      )}
      {now.schedule && now.notify === "crosses" && (
        <span className="flex items-center gap-1" data-testid={`watch-${item.id}`}>
          <select className={field} aria-label="Column to watch" value={line.column} disabled={busy} onChange={(e) => setLine({ ...line, column: e.target.value })}>
            <option value="">Column</option>
            {numeric.map((c) => <option key={c} value={c}>{human(c)}</option>)}
          </select>
          <select className={field} aria-label="Above or below" value={line.op} disabled={busy} onChange={(e) => setLine({ ...line, op: e.target.value as Watch["op"] })}>
            <option value="above">above</option>
            <option value="below">below</option>
          </select>
          <input className={`${field} w-20`} aria-label="Line" inputMode="decimal" value={line.value} disabled={busy} onChange={(e) => setLine({ ...line, value: e.target.value })} />
          <button type="button" className={field} disabled={busy || !ready} onClick={saveLine}>Watch</button>
          {now.watch && <span>Watching {watchWords(now.watch)}</span>}
        </span>
      )}
      {now.schedule && item.last_run && <span>{item.last_run}</span>}
      <TellMeWhen item={item} />
      {problem && <span role="alert" className="text-fg">{problem}</span>}
    </div>
  );
}

function watchSubject(w: Watch): string {
  const col = human(w.column).toLowerCase();
  const of = w.where ? ` in ${w.where.value}` : "";
  return w.row === "latest" ? `the latest ${col}${of}` : w.row === "total" ? `the total ${col}${of}` : `${col}${of}`;
}

export function watchWords(w: Watch): string {
  return `${watchSubject(w)} ${w.op} ${w.value}`;
}

export function tellMeWhenHref(item: InsightInfo, words: string): string {
  const q = `Tell me when ${words.trim()} (my pinned chart "${item.title}")`;
  return `/ask?q=${encodeURIComponent(q)}&page=${encodeURIComponent(`/insights#insight-${item.id}`)}`;
}

function TellMeWhen({ item }: { item: InsightInfo }) {
  const [words, setWords] = useState("");
  const go = useRef<HTMLAnchorElement>(null);
  const ready = words.trim().length > 2;
  return (
    <span className="flex items-center gap-1" data-testid={`tell-${item.id}`}>
      <label className="flex items-center gap-1">
        Tell me when
        <input className="h-7 w-52 rounded-md border border-border bg-bg px-1.5 text-[12px]" value={words} maxLength={300}
          placeholder="USD revenue drops under 400k" onChange={(e) => setWords(e.target.value)}
          onKeyDown={(e) => { if (e.key === "Enter" && ready) go.current?.click(); }} />
      </label>
      {ready
        ? <Link ref={go} prefetch={false} href={tellMeWhenHref(item, words)} className={`${quiet} inline-flex items-center`}>Set up</Link>
        : <span className={`${quiet} inline-flex items-center opacity-50`} aria-disabled="true">Set up</span>}
    </span>
  );
}

export const NEAR_MARGIN = "240px 0px";

export const MAX_CONCURRENT_INSIGHT_FETCHES = 4;
let activeInsightFetches = 0;
const insightFetchQueue: Array<() => void> = [];

/** Module-level concurrency gate (max 4 simultaneous `getInsight` requests) to prevent first-open request storms. */
export function scheduleInsightFetch<T>(signal: AbortSignal, runTask: () => Promise<T>): Promise<T> {
  if (signal.aborted) {
    return Promise.reject(new DOMException("Aborted", "AbortError"));
  }
  const start = (): Promise<T> => {
    if (signal.aborted) {
      return Promise.reject(new DOMException("Aborted", "AbortError"));
    }
    activeInsightFetches += 1;
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      activeInsightFetches = Math.max(0, activeInsightFetches - 1);
      const next = insightFetchQueue.shift();
      if (next) next();
    };
    return runTask().finally(release);
  };
  if (activeInsightFetches < MAX_CONCURRENT_INSIGHT_FETCHES) {
    return start();
  }
  return new Promise<T>((resolve, reject) => {
    const entry = () => {
      signal.removeEventListener("abort", onAbort);
      if (signal.aborted) {
        reject(new DOMException("Aborted", "AbortError"));
        return;
      }
      start().then(resolve, reject);
    };
    const onAbort = () => {
      const idx = insightFetchQueue.indexOf(entry);
      if (idx >= 0) insightFetchQueue.splice(idx, 1);
      reject(new DOMException("Aborted", "AbortError"));
    };
    signal.addEventListener("abort", onAbort, { once: true });
    insightFetchQueue.push(entry);
  });
}

function isTarget(id: string): boolean {
  return typeof window !== "undefined" && window.location.hash === `#insight-${id}`;
}

export type TileEntry = { result?: InsightResult; error?: { code: string; message?: string; status: number }; later?: boolean; waiting?: boolean };

/** What a person can do to a tile while arranging their dashboard. */
export type Arrange = {
  up?: () => void;
  down?: () => void;
  off: () => void;
  startPointer: (e: React.PointerEvent<HTMLElement>) => void;
  dragging: boolean;
  dragOver?: boolean;
};

/** Pointer-based direct drag hooks available on every tile even outside Customize mode. */
export type QuickDrag = {
  startPointer: (e: React.PointerEvent<HTMLElement>) => void;
  stepUp?: () => void;
  stepDown?: () => void;
  dragging: boolean;
  dragOver?: boolean;
};

export const InsightTile = memo(function InsightTile({
  item,
  onRemoved,
  entry,
  streaming,
  arrange,
  quickDrag,
  sizeOverride,
  heightOverride,
  chartKindOverride,
  onResize,
  onHeightResize,
  onChartKind,
  onSetTrigger,
  onRemoveFromCanvas,
  fillSolo,
  measureDimensions,
  forceInspectOpen = false,
}: {
  item: InsightInfo;
  onRemoved?: () => void;
  entry?: TileEntry;
  streaming?: boolean;
  arrange?: Arrange;
  quickDrag?: QuickDrag;
  sizeOverride?: BentoSize;
  heightOverride?: BentoHeight;
  chartKindOverride?: TileChartKind;
  onResize?: (size: BentoSize) => void;
  onHeightResize?: (height: BentoHeight) => void;
  onChartKind?: (kind: TileChartKind) => void;
  onSetTrigger?: () => void;
  onRemoveFromCanvas?: () => void;
  fillSolo?: boolean;
  measureDimensions?: readonly string[];
  forceInspectOpen?: boolean;
}) {
  const [read, setData] = useState<InsightResult | null>(() => (streaming !== undefined && !entry?.later && entry?.result ? entry.result : null));
  const data = useMemo(() => sayWithheld(read), [read]);
  const [error, setError] = useState<unknown>(() => (streaming !== undefined && !entry?.later && entry?.error ? new ApiError(entry.error.status, entry.error.code, undefined, entry.error.message) : null));
  const [open, setOpen] = useState(false);
  const [sqlDirect, setSqlDirect] = useState(false);
  const advanced = useAdvanced();
  const [techLineageOpen, setTechLineageOpen] = useState(false);
  const [glassBoxOpen, setGlassBoxOpen] = useState(forceInspectOpen);
  useEffect(() => {
    if (forceInspectOpen) setGlassBoxOpen(true);
  }, [forceInspectOpen]);
  const [compareMode, setCompareMode] = useState<"benchmark" | "currency" | null>(null);
  const [infoOpen, setInfoOpen] = useState(false);
  const [whyOpen, setWhyOpen] = useState(false);
  const [researchInitialMode, setResearchInitialMode] = useState<ResearchMode | null>(null);
  const [queuedFollowUp, setQueuedFollowUp] = useState<string | null>(null);
  const [scheduleOpen, setScheduleOpen] = useState(false);
  const [pinnedHome, setPinnedHome] = useState(false);
  const [pinToast, setPinToast] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [showAllChartKinds, setShowAllChartKinds] = useState(false);
  const menuRef = useRef<HTMLDivElement>(null);
  const popoverRef = useRef<HTMLDivElement>(null);
  const [menuPos, setMenuPos] = useState<{ top?: number; bottom?: number; right: number; maxHeight: number } | null>(null);
  const [view, setView] = useState<"chart" | "table">(() => (chartKindOverride === "table" ? "table" : "chart"));
  useEffect(() => {
    if (chartKindOverride === "table") setView("table");
    else if (chartKindOverride) setView("chart");
  }, [chartKindOverride]);
  useEffect(() => {
    if (!menuOpen) setShowAllChartKinds(false);
  }, [menuOpen]);
  useEffect(() => {
    if (sqlDirect) setTechLineageOpen(true);
  }, [sqlDirect]);
  const [round, setRound] = useState(0);
  const [refreshing, setRefreshing] = useState(false);
  const [preparing, setPreparing] = useState(() => Boolean(entry?.waiting));
  const [all, setAll] = useState(false);
  const [proposeState, setProposeState] = useState<"idle" | "saving" | "sent" | "failed">("idle");
  const [proposeProblem, setProposeProblem] = useState("");
  const retry = useCallback(() => setRound((n) => n + 1), []);
  const [filtered, setFiltered] = useState(false);
  const [work, setWork] = useState<InsightResult["work"]>(null);
  useEffect(() => {
    if (data?.work && !filtered) setWork(data.work);
  }, [data, filtered]);
  useLayoutEffect(() => {
    if (!menuOpen) {
      setMenuPos(null);
      return;
    }
    const place = () => {
      const el = menuRef.current;
      if (!el) return;
      const r = el.getBoundingClientRect();
      const vw = window.innerWidth || 1280;
      const vh = window.innerHeight || 800;
      const estH = 640;
      const maxMenuH = Math.min(Math.floor(vh * 0.82), estH);
      const spaceBelow = vh - r.bottom - 16;
      const spaceAbove = r.top - 16;
      const neededH = Math.min(maxMenuH, 580);
      const openBelow = spaceBelow >= neededH || spaceBelow >= spaceAbove;
      const right = Math.min(Math.max(8, vw - r.right), Math.max(8, vw - 264));
      if (openBelow) {
        const avail = vh - (r.bottom + 6) - 12;
        if (avail < neededH) {
          setMenuPos({ bottom: 12, right, maxHeight: Math.max(240, Math.min(maxMenuH, vh - 24)) });
        } else {
          const top = Math.max(12, r.bottom + 6);
          setMenuPos({ top, right, maxHeight: Math.max(240, Math.min(maxMenuH, vh - top - 12)) });
        }
      } else {
        const avail = r.top - 18;
        if (avail < neededH) {
          setMenuPos({ top: 12, right, maxHeight: Math.max(240, Math.min(maxMenuH, vh - 24)) });
        } else {
          const bottom = Math.max(12, vh - r.top + 6);
          setMenuPos({ bottom, right, maxHeight: Math.max(240, Math.min(maxMenuH, r.top - 18)) });
        }
      }
    };
    place();
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [menuOpen]);
  useEffect(() => {
    if (!menuOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      const target = e.target as Node;
      if (menuRef.current?.contains(target) || popoverRef.current?.contains(target)) return;
      setMenuOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenuOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [menuOpen]);

  const here = useRef<HTMLElement>(null);
  const fed = streaming !== undefined && round === 0 && !entry?.later && (Boolean(entry) || streaming);
  useEffect(() => {
    if (entry?.waiting && !data) setPreparing(true);
  }, [entry?.waiting, data]);
  useEffect(() => {
    if (!fed) return;
    if (entry?.result) { setData(entry.result); setError(null); setPreparing(false); }
    else if (entry?.error) { setError(new ApiError(entry.error.status, entry.error.code, undefined, entry.error.message)); setPreparing(false); }
  }, [fed, entry]);

  const noObserver = typeof IntersectionObserver === "undefined";
  const [near, setNear] = useState(() => noObserver || isTarget(item.id));
  const [inView, setInView] = useState(() => noObserver || isTarget(item.id));
  const body = useRef<HTMLDivElement>(null);
  const drawnHeight = useRef(180);
  useEffect(() => {
    if (!here.current || typeof IntersectionObserver === "undefined") return;
    const seen = new IntersectionObserver((entries) => {
      const on = entries.some((e) => e.isIntersecting);
      if (on) setNear(true);
      else if (body.current?.offsetHeight) drawnHeight.current = body.current.offsetHeight;
      setInView(on);
    }, { rootMargin: NEAR_MARGIN });
    seen.observe(here.current);
    return () => seen.disconnect();
  }, []);
  useEffect(() => {
    if (fed || !near) return;
    const ctl = new AbortController();
    setError(null);
    setRefreshing(round > 0);
    const onStored = Object.assign((d: InsightResult) => { setPreparing(false); setData(d); }, {
      onFilling: () => { if (!ctl.signal.aborted) setPreparing(true); },
    });
    scheduleInsightFetch(ctl.signal, () => getInsight(item.id, ctl.signal, round > 0, onStored)).then(
      (d) => { setData(d); setPreparing(false); setRefreshing(false); },
      (e) => { if (!ctl.signal.aborted) { setError(e); setPreparing(false); setRefreshing(false); } },
    );
    return () => ctl.abort();
  }, [item.id, round, near, fed]);
  // the canvas's top row shows when its tiles were last read, and can refresh them all at once
  const readAt = data?.read_at ?? null;
  useEffect(() => {
    if (readAt && typeof window !== "undefined") window.dispatchEvent(new CustomEvent("workbench:insight-read", { detail: readAt }));
  }, [readAt]);
  useEffect(() => {
    const again = () => { setFiltered(false); retry(); };
    window.addEventListener("workbench:insights-refresh", again);
    return () => window.removeEventListener("workbench:insights-refresh", again);
  }, [retry]);
  useEffect(() => {
    if (data && typeof window !== "undefined" && window.location.hash === `#insight-${item.id}`) {
      here.current?.scrollIntoView?.({ block: "start" });
    }
  }, [data, item.id]);

  const remove = async () => {
    try {
      await deleteInsight(item.id);
      onRemoved?.();
    } catch (e) {
      setError(e);
    }
  };
  const propose = async () => {
    if (!data?.sql) return;
    setProposeState("saving");
    setProposeProblem("");
    try {
      await proposeMeasureCandidate({
        insight_id: item.id,
        title: item.title,
        question: item.question || undefined,
        sql: data.sql,
        source_kind: "saved_tile",
      });
      setProposeState("sent");
    } catch (e) {
      setProposeProblem(plainError(e));
      setProposeState("failed");
    }
  };

  const [dragSizePreview, setDragSizePreview] = useState<BentoSize | null>(null);
  const [dragHeightPreview, setDragHeightPreview] = useState<BentoHeight | null>(null);
  const [resizingNow, setResizingNow] = useState(false);

  const effectiveSize: BentoSize = dragSizePreview ?? sizeOverride ?? defaultTileSize(item, data);
  const effectiveHeight: BentoHeight | undefined = dragHeightPreview ?? heightOverride;
  const wideTableActive = view === "table" && (data?.columns?.length ?? 0) >= 6;
  const expandedFullRow = !arrange && !dragSizePreview && (open || whyOpen || glassBoxOpen || wideTableActive);
  const colSpanClass = expandedFullRow
    ? "lg:col-span-12"
    : fillSolo && !sizeOverride && !dragSizePreview && effectiveSize === "m"
      ? "lg:col-span-12"
      : BENTO_COL_SPAN[effectiveSize];
  const chartBoxClass = effectiveHeight ? BENTO_HEIGHT_BOX[effectiveHeight] : BENTO_CHART_BOX[effectiveSize];

  const startPointerResize = (e: React.PointerEvent<HTMLButtonElement>) => {
    if (!onResize || e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const tileEl = here.current;
    const gridEl = tileEl?.closest('[data-testid="bento-grid"]') as HTMLElement | null;
    const gridW = gridEl?.getBoundingClientRect().width || tileEl?.getBoundingClientRect().width || 960;
    const tileStartW = tileEl?.getBoundingClientRect().width || (gridW * BENTO_SIZE_COLS[effectiveSize]) / 12;
    const startX = e.clientX;
    const startY = e.clientY;
    const startHeight: BentoHeight = effectiveHeight ?? "standard";
    let latestSize: BentoSize = effectiveSize;
    let latestHeight: BentoHeight = startHeight;

    setResizingNow(true);
    setDragSizePreview(latestSize);
    setDragHeightPreview(startHeight);

    const onMove = (ev: PointerEvent) => {
      const dx = ev.clientX - startX;
      const dy = ev.clientY - startY;
      const nextCols = Math.max(3, Math.min(12, ((tileStartW + dx) / Math.max(320, gridW)) * 12));
      latestSize = snapColsToBentoSize(nextCols);
      latestHeight = snapHeightDeltaToBentoHeight(startHeight, dy);
      setDragSizePreview(latestSize);
      setDragHeightPreview(latestHeight);
    };

    const onUp = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      window.removeEventListener("pointercancel", onUp);
      setResizingNow(false);
      setDragSizePreview(null);
      setDragHeightPreview(null);
      onResize(latestSize);
      if (onHeightResize && latestHeight !== startHeight) {
        onHeightResize(latestHeight);
      }
    };

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
    window.addEventListener("pointercancel", onUp);
  };

  const activeDrag = arrange ?? quickDrag;
  const pendingScrollRef = useRef<{
    main: HTMLElement | null;
    mainY: number;
    scroller: HTMLElement | null;
    scrollerY: number;
    winY: number;
  } | null>(null);
  const scrollCleanupRef = useRef<(() => void) | null>(null);
  const [scrollGuardTick, setScrollGuardTick] = useState(0);

  const restoreSavedScroll = useCallback(() => {
    const snap = pendingScrollRef.current;
    if (!snap || typeof window === "undefined") return;
    if (snap.main && snap.mainY > 20 && snap.main.scrollTop < snap.mainY - 120) {
      snap.main.scrollTop = snap.mainY;
    }
    if (snap.scroller && snap.scroller !== snap.main && snap.scrollerY > 20 && snap.scroller.scrollTop < snap.scrollerY - 120) {
      snap.scroller.scrollTop = snap.scrollerY;
    }
    if (snap.winY > 20 && window.scrollY < snap.winY - 120) {
      window.scrollTo({ top: snap.winY, behavior: "instant" as ScrollBehavior });
    }
  }, []);

  useLayoutEffect(() => {
    if (scrollGuardTick === 0) return;
    restoreSavedScroll();
  }, [scrollGuardTick, restoreSavedScroll]);

  useEffect(() => () => {
    scrollCleanupRef.current?.();
    scrollCleanupRef.current = null;
  }, []);

  const preserveScroll = useCallback((fn: () => void) => {
    if (typeof window === "undefined") {
      fn();
      return;
    }
    scrollCleanupRef.current?.();
    scrollCleanupRef.current = null;

    const main = document.getElementById("wmain");
    const mainY = main?.scrollTop ?? 0;
    const winY = window.scrollY;
    let scroller: HTMLElement | null = here.current?.parentElement ?? null;
    while (scroller) {
      const ov = window.getComputedStyle(scroller).overflowY;
      if ((ov === "auto" || ov === "scroll") && scroller.scrollHeight > scroller.clientHeight + 4) break;
      scroller = scroller.parentElement;
    }
    const scrollerY = scroller?.scrollTop ?? 0;
    pendingScrollRef.current = { main, mainY, scroller, scrollerY, winY };
    fn();
    setScrollGuardTick((n) => n + 1);

    let active = true;
    const onScrollGuard = () => {
      if (!active) return;
      restoreSavedScroll();
    };
    const cancelGuard = () => {
      if (!active) return;
      active = false;
      pendingScrollRef.current = null;
      main?.removeEventListener("scroll", onScrollGuard);
      window.removeEventListener("scroll", onScrollGuard);
      window.removeEventListener("wheel", cancelGuard);
      window.removeEventListener("touchstart", cancelGuard);
      window.removeEventListener("keydown", onKeyGuard);
    };
    const onKeyGuard = (e: KeyboardEvent) => {
      if (["ArrowUp", "ArrowDown", "PageUp", "PageDown", "Home", "End", " "].includes(e.key)) {
        cancelGuard();
      }
    };
    main?.addEventListener("scroll", onScrollGuard, { passive: true });
    window.addEventListener("scroll", onScrollGuard, { passive: true });
    window.addEventListener("wheel", cancelGuard, { passive: true, once: true });
    window.addEventListener("touchstart", cancelGuard, { passive: true, once: true });
    window.addEventListener("keydown", onKeyGuard, { passive: true });

    let raf2 = 0;
    const raf1 = requestAnimationFrame(() => {
      restoreSavedScroll();
      raf2 = requestAnimationFrame(() => {
        restoreSavedScroll();
      });
    });
    const timer = window.setTimeout(() => {
      cancelGuard();
    }, 450);

    scrollCleanupRef.current = () => {
      cancelAnimationFrame(raf1);
      if (raf2) cancelAnimationFrame(raf2);
      window.clearTimeout(timer);
      cancelGuard();
    };
  }, [restoreSavedScroll]);
  const kpi = useMemo(() => extractKpiSummary(item, data), [item, data]);
  const own = useMemo(() => (data && !data.drawn && !data.not_measurable ? measureView(item, data) : null), [item, data]);
  const synthesizedDrawn = useMemo(
    () => (data && !data.drawn && !data.not_measurable ? rowsToDrawnChart(item, data) : null),
    [item, data],
  );
  const availableChartKinds = useMemo(
    () => compatibleChartKinds(data?.drawn ?? synthesizedDrawn, data),
    [data, synthesizedDrawn],
  );
  const effectiveDrawn = useMemo(() => {
    const rawBase = data?.drawn ?? (chartKindOverride && chartKindOverride !== "table" ? synthesizedDrawn : null);
    const polished = polishTileChart(item, data, rawBase);
    return polished ? applyChartKindOverride(polished, chartKindOverride) : null;
  }, [item, data, synthesizedDrawn, chartKindOverride]);
  const effectiveOwn = useMemo(
    () => (own && own.kind === "chart" ? { ...own, drawn: applyChartKindOverride(own.drawn, chartKindOverride) } : own),
    [own, chartKindOverride],
  );
  const resolvedChartKind = useMemo<TileChartKind>(() => {
    if (chartKindOverride) return chartKindOverride;
    if (view === "table") return "table";
    const shown = effectiveOwn?.kind === "chart" ? countBars(effectiveOwn.drawn, item.id) : effectiveDrawn ? countBars(effectiveDrawn, item.id) : null;
    if (!shown) return effectiveOwn?.kind === "kpi" || kpi?.kind === "kpi" ? "kpi" : "table";
    if (shown.kind === "bar") {
      if (shown.spec?.horizontal) return "horizontal_bar";
      if (shown.spec?.stacked) return "stacked_bar";
      return "bar";
    }
    return (shown.kind as TileChartKind) || "bar";
  }, [chartKindOverride, view, effectiveOwn, effectiveDrawn, item.id, kpi]);
  const negativeRisk = useMemo(() => isNegativeRiskTile(item, data), [item, data]);
  const explicitNonKpiChart = Boolean(chartKindOverride && chartKindOverride !== "kpi" && chartKindOverride !== "table");
  const isPureKpiCard = Boolean(
    kpi &&
    view === "chart" &&
    !explicitNonKpiChart &&
    (chartKindOverride === "kpi" ||
      (kpi.kind === "kpi" &&
        (effectiveDrawn?.kind === "kpi" || (!effectiveDrawn && (data?.rows ?? []).length === 1 && (data?.columns ?? []).length === 1)))),
  );
  const showCompactKpiStrip = Boolean(
    kpi &&
    view === "chart" &&
    effectiveDrawn &&
    effectiveDrawn.kind !== "pie" &&
    effectiveDrawn.kind !== "table" &&
    !effectiveDrawn.panels?.length,
  );
  const domainCaption = item.measure?.owner || (item.group ? item.group.replace(/^Measures:\s*/i, "") : "");
  const tileCurrency = useMemo(() => detectTileCurrency(item, data), [item, data]);
  const hasMeasureWhy = Boolean(item.measure && item.id.startsWith("measure_") && (data?.columns ?? []).includes("month"));

  const asOfDate = data?.drawn?.as_of ?? data?.as_of ?? null;
  const isMultiPanel = Boolean(data?.drawn?.panels?.length);
  const isCurrencyFacet = isMultiPanel && CURRENCY_FACET.test(data?.drawn?.spec?.facet ?? "");
  const isTimeSeries = Boolean(data?.drawn && timeAxis(data.drawn));
  const rowCount = data ? (data.row_count ?? data.rows?.length ?? 0) : 0;
  const totalPoints = data?.drawn ? chartPointCount(data.drawn, data.total_rows ?? rowCount) : 0;
  const isCut = Boolean(data?.drawn && topOf(data.drawn) !== data.drawn);
  const cutWord = isTimeSeries ? "Last" : "Top";
  const countText = data
    ? isCut && !all
      ? isMultiPanel
        ? isCurrencyFacet
          ? `${cutWord} ${TOP} per currency`
          : `${cutWord} ${TOP} per group`
        : `${cutWord} ${TOP} of ${totalPoints}`
      : data.truncated
        ? data.total_rows
          ? `First ${rowCount} of ${data.total_rows} rows`
          : `First ${rowCount} rows (more not counted)`
        : `${rowCount} ${rowCount === 1 ? "row" : "rows"}`
    : "";
  // the date the figures are as of is in the footer's tooltip and in Details; the bar keeps what changes what you see
  const asOfTitle = asOfDate ? `As of ${formatDate(asOfDate, { short: true })}` : undefined;
  // "Show all N" already says how many there are: the count is not said twice in the bar
  const footerMeta = [
    // "Top 8 of 13" / "Last 8 of 13" beside "Show all 13" says the count twice; "Top 8 per currency" stays
    isCut && view === "chart" && /^(?:Top|Last) \d+ of /.test(countText) ? null : countText || null,
    data?.read_at && (data.truncated || isBeforeToday(asOfDate)) ? `read ${ago(data.read_at)}` : null,
    refreshing ? "updating" : round > 0 && error ? "refresh failed" : null,
  ].filter(Boolean);

  const toggleSqlInspector = () => {
    preserveScroll(() => {
      if (open && sqlDirect) {
        setOpen(false);
        setSqlDirect(false);
      } else {
        setOpen(true);
        setSqlDirect(true);
      }
    });
  };

  return (
    <section
      id={`insight-${item.id}`}
      ref={here}
      data-bento-size={effectiveSize}
      data-bento-height={effectiveHeight ?? "standard"}
      data-flip-id={item.id}
      data-drag-target={activeDrag?.dragOver ? "true" : undefined}
      className={cn(
        "group/tile relative flex min-w-0 scroll-mt-24 flex-col gap-3 rounded-xl border bg-bg p-4 transition-[border-color,opacity,background-color] duration-150 ease-[cubic-bezier(0.22,1,0.36,1)]",
        colSpanClass,
        resizingNow
          ? "z-10 border-accent ring-1 ring-accent/40 select-none"
          : activeDrag?.dragOver
            ? "border-accent bg-row-on/80 ring-1 ring-accent/40"
            : arrange
              ? "border-border-strong/90 hover:border-fg/40"
              : "border-border/80 hover:border-border-strong",
        activeDrag?.dragging && "opacity-45 ring-1 ring-accent/40",
      )}
      data-testid={`insight-${item.id}`}
      data-tone={toneOfGroup(item.measure?.owner || item.group)}
      style={negativeRisk ? ({ "--tone": "var(--late, #c53030)" } as React.CSSProperties) : undefined}
      aria-labelledby={`insight-${item.id}-title`}
    >
      {/* Inverted-Pyramid Tile Header: Crisp 13px Title + Domain Caption on left, subtle overflow menu on right */}
      <header className="space-y-2">
        <div className="flex items-start justify-between gap-2">
          <div className="flex min-w-0 flex-1 items-start gap-1.5">
            {activeDrag && (
              <button
                type="button"
                aria-label={`Drag handle for ${item.title}`}
                title="Drag to reorder"
                onPointerDown={(e) => {
                  if (!resizingNow) activeDrag.startPointer(e);
                }}
                onKeyDown={(e) => {
                  const goUp = arrange?.up ?? quickDrag?.stepUp;
                  const goDown = arrange?.down ?? quickDrag?.stepDown;
                  if (e.key === "ArrowUp" && goUp) { e.preventDefault(); goUp(); }
                  if (e.key === "ArrowDown" && goDown) { e.preventDefault(); goDown(); }
                }}
                className={cn(
                  "inline-flex touch-none cursor-grab items-center justify-center rounded-md text-faint transition-opacity hover:bg-hover hover:text-fg active:cursor-grabbing",
                  arrange || activeDrag.dragging
                    ? "mt-0.5 size-5 shrink-0 opacity-100 text-muted"
                    : "absolute top-3.5 left-0.5 size-4 opacity-0 group-hover/tile:opacity-100 focus-visible:opacity-100",
                )}
                data-testid={`drag-handle-${item.id}`}
              >
                <GripVertical className="size-3.5" strokeWidth={2} aria-hidden />
              </button>
            )}
            <div className="min-w-0 flex-1">
              {domainCaption && (
                <p className="tile-kicker">{[domainCaption, (data?.drawn?.labels ?? []).some((l) => /^\d{4}-\d{2}/.test(String(l))) ? "by month" : null].filter(Boolean).join(" · ")}</p>
              )}
              <div className="flex items-baseline gap-2">
                <h3
                  id={`insight-${item.id}-title`}
                  className="min-w-0 truncate text-[13px] font-semibold leading-5 tracking-[-0.01em] text-fg"
                  title={item.title}
                >
                  {item.title}
                </h3>
                {item.measure ? (
                  <button
                    type="button"
                    onClick={() => preserveScroll(() => {
                      setOpen(true);
                      setSqlDirect(true);
                    })}
                    title={`${item.measure.name}: ${item.measure.definition} (${definitionMeta(item.measure)})`}
                    className="hidden shrink-0 items-center gap-1 rounded-md border border-border bg-surface px-1.5 py-0.5 text-[10.5px] font-medium text-muted transition-colors hover:text-fg sm:inline-flex cursor-pointer"
                    data-testid={`verified-pill-${item.id}`}
                  >
                    <span>{item.measure.version ? `Definition ${item.measure.version}` : "Definition"}</span>
                    <span className="sr-only">{item.measure.owner}</span>
                  </button>
                ) : null}
              </div>
              <TrustFaceLine item={item} />
            </div>
          </div>

          <div className="flex shrink-0 items-center gap-1.5">
            {pinToast && (
              <span
                role="status"
                data-testid={`pin-home-toast-${item.id}`}
                className="inline-flex items-center gap-1 rounded-md border border-ok/30 bg-ok/10 px-2 py-0.5 text-[11px] font-medium text-ok"
              >
                <Check className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
                Pinned to Home
              </span>
            )}
            {/* Customize Resize Presets in Arrange Mode */}
            {arrange && onResize && (
              <div
                className="inline-flex shrink-0 items-center rounded-md border border-border bg-bg p-0.5"
                role="group"
                aria-label={`Resize ${item.title}`}
                data-testid={`tile-resize-${item.id}`}
              >
                {BENTO_SIZE_OPTIONS.map((opt) => (
                  <button
                    key={opt.size}
                    type="button"
                    aria-pressed={effectiveSize === opt.size}
                    title={opt.label}
                    onClick={() => onResize(opt.size)}
                    className={cn(
                      "inline-flex h-5 items-center rounded px-1.5 text-[11px] font-medium cursor-pointer",
                      effectiveSize === opt.size
                        ? "bg-fg text-bg"
                        : "text-muted hover:bg-hover hover:text-fg",
                    )}
                  >
                    {opt.short}
                  </button>
                ))}
              </div>
            )}

            {/* 1-click Pin to sidebar for this insight tile */}
            {!arrange && (
              <SidebarPinButton
                id={`insight:${item.id}`}
                label={item.title}
                href={`/insights?i=${encodeURIComponent(item.id)}`}
                kind="insight"
                compact
                iconOnly
                testId={`tile-pin-sidebar-${item.id}`}
                className="border-transparent bg-transparent opacity-0 hover:border-border group-hover/tile:opacity-100 focus-visible:opacity-100 aria-pressed:opacity-100 [@media(hover:none)]:opacity-100"
              />
            )}

            {/* One-click hover remove from canvas so users can drop any unwanted chart without entering edit mode */}
            {!arrange && onRemoveFromCanvas && (
              <button
                type="button"
                aria-label={`Remove ${item.title} from canvas`}
                title="Remove from My charts"
                onClick={onRemoveFromCanvas}
                data-testid={`tile-quick-remove-${item.id}`}
                className="inline-flex size-7 items-center justify-center rounded-md text-faint opacity-0 transition-opacity hover:bg-hover hover:text-fg focus-visible:opacity-100 group-hover/tile:opacity-100 cursor-pointer"
              >
                <X className="size-3.5" strokeWidth={2} aria-hidden />
              </button>
            )}

            {/* Clean Genie "..." overflow menu holding Why?, Layout, Export, Schedule, Definition, Remove */}
            {!arrange && (data || item.saved || onResize || onRemoveFromCanvas) && (
              <div ref={menuRef} className="relative">
                <button
                  type="button"
                  aria-expanded={menuOpen}
                  aria-haspopup="menu"
                  aria-label={`More actions for ${item.title}`}
                  title="Tile actions"
                  onClick={() => setMenuOpen((v) => !v)}
                  data-testid={`tile-menu-${item.id}`}
                  className={cn(
                    "inline-flex size-7 items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer",
                    menuOpen && "bg-surface-2 text-fg",
                  )}
                >
                  <MoreHorizontal className="size-4" strokeWidth={2} aria-hidden />
                </button>

                {menuOpen &&
                  (() => {
                    const coreKindOrder: readonly TileChartKind[] = ["bar", "line", "area", "kpi", "table"];
                    const coreKinds = availableChartKinds.filter((opt) => coreKindOrder.includes(opt.kind) || opt.kind === resolvedChartKind);
                    const extraKinds = availableChartKinds.filter((opt) => !coreKinds.some((c) => c.kind === opt.kind));
                    const shownKinds = showAllChartKinds ? availableChartKinds : coreKinds;
                    const popover = (
                      <div
                        ref={popoverRef}
                        data-dir="w"
                        role="menu"
                        aria-label={`Actions for ${item.title}`}
                        data-testid={`tile-menu-popover-${item.id}`}
                        style={{
                          backgroundColor: "var(--bg, #ffffff)",
                          ...(menuPos
                            ? {
                                ...(menuPos.top !== undefined ? { top: menuPos.top } : {}),
                                ...(menuPos.bottom !== undefined ? { bottom: menuPos.bottom } : {}),
                                right: menuPos.right,
                                maxHeight: menuPos.maxHeight,
                              }
                            : {}),
                        }}
                        className="fixed z-50 max-h-[min(82vh,640px)] w-64 space-y-1 overflow-y-auto rounded-lg border border-border-strong bg-bg px-2 pt-2 pb-2.5 text-[12.5px] text-fg shadow-xl"
                      >
                    <div className="space-y-0.5 [&_a]:py-[5px] [&_button]:py-[5px]">
                      <Link
                        prefetch={false}
                        role="menuitem"
                        href="/ask?port=1"
                        onClick={() => {
                          setMenuOpen(false);
                          portToAsk(
                            insightTilePortPayload(
                              { id: item.id, title: item.title, group: item.group },
                              data ?? undefined,
                            ),
                          );
                        }}
                        data-testid={`tile-open-ask-${item.id}`}
                        className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover"
                      >
                        <ArrowUpRight className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                        <span>Open in Ask</span>
                      </Link>
                      {data && !data.not_measurable && (
                        hasMeasureWhy ? (
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => {
                              setWhyOpen((v) => !v);
                              setMenuOpen(false);
                            }}
                            {...hoverPrefetchProps(`insights-why:${item.id}`, () => {
                              void loadWhyDidItChange();
                            })}
                            data-testid={`why-trigger-${item.id}`}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                          >
                            <GitBranch className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                            <span>{whyOpen ? "Hide breakdown" : "Why did it change?"}</span>
                          </button>
                        ) : (
                          <Link
                            prefetch={false}
                            role="menuitem"
                            href={`/ask?q=${encodeURIComponent(askAbout(item.title))}`}
                            onClick={() => {
                              setMenuOpen(false);
                              portToAsk(
                                insightTilePortPayload(
                                  { id: item.id, title: item.title, group: item.group },
                                  data,
                                  { autoSubmit: true, matchQuery: askAbout(item.title) },
                                ),
                              );
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover"
                          >
                            <Sparkles className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                            <span>Investigate in Ask</span>
                          </Link>
                        )
                      )}

                      {advanced && data?.sql && (
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setOpen(true);
                            setSqlDirect(true);
                            setMenuOpen(false);
                          }}
                          data-testid={`menu-sql-${item.id}`}
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                        >
                          <Code2 className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                          <span>SQL &amp; Data</span>
                        </button>
                      )}

                      {data && !data.not_measurable && (
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setOpen(true);
                            setSqlDirect(false);
                            setMenuOpen(false);
                            window.setTimeout(() => {
                              document.querySelector<HTMLInputElement>(`[data-testid="tile-followup-input-${item.id}"]`)?.focus({ preventScroll: true });
                            }, 40);
                          }}
                          data-testid={`menu-followup-${item.id}`}
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                        >
                          <MessageSquare className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                          <span>Refine or drill down</span>
                        </button>
                      )}

                      {data && !data.not_measurable && (
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setResearchInitialMode("forecast");
                            setOpen(true);
                            setSqlDirect(false);
                            setMenuOpen(false);
                          }}
                          data-testid={`menu-research-${item.id}`}
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                        >
                          <TrendingUp className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                          <span>Forecast &amp; anomalies</span>
                        </button>
                      )}

                      {data && !data.not_measurable && (
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            preserveScroll(() => setGlassBoxOpen((v) => !v));
                            setMenuOpen(false);
                          }}
                          data-testid={`menu-glass-box-${item.id}`}
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                        >
                          <HelpCircle className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                          <span>{glassBoxOpen ? "Hide calculation" : "How it is calculated"}</span>
                        </button>
                      )}

                      {data && !data.not_measurable && (data.rows?.length ?? 0) > 0 && (
                        <>
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => {
                              saveCsv(data.columns ?? [], data.rows ?? [], data.title);
                              setMenuOpen(false);
                            }}
                            data-testid={`tile-export-csv-${item.id}`}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                          >
                            <Download className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                            <span>Export CSV</span>
                          </button>
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => {
                              setMenuOpen(false);
                              void saveExcel({
                                title: data.title,
                                tables: [{
                                  title: data.title,
                                  columns: data.columns ?? [],
                                  rows: data.rows ?? [],
                                  sql: data.sql,
                                  as_of: data.as_of,
                                  total_rows: data.total_rows ?? null,
                                  truncated: Boolean(data.truncated),
                                }],
                              }, data.title);
                            }}
                            data-testid={`tile-export-xlsx-${item.id}`}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                          >
                            <FileSpreadsheet className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                            <span>Export Excel</span>
                          </button>
                        </>
                      )}

                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => {
                          setFiltered(false);
                          retry();
                          setMenuOpen(false);
                        }}
                        data-testid={`tile-refresh-${item.id}`}
                        className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                      >
                        <RotateCw className={cn("size-3.5 text-muted", refreshing && "animate-spin")} strokeWidth={2} aria-hidden />
                        <span>Refresh live data</span>
                      </button>

                      {onSetTrigger && (
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setMenuOpen(false);
                            onSetTrigger();
                          }}
                          data-testid={`set-trigger-${item.id}`}
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                        >
                          <Bell className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                          <span>Set alert</span>
                        </button>
                      )}

                      {item.saved && (
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setScheduleOpen((v) => !v);
                            setMenuOpen(false);
                          }}
                          data-testid={`schedule-trigger-${item.id}`}
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                        >
                          <Clock className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                          <span>{item.schedule ? `Schedule (${item.schedule})` : "Schedule alerts"}</span>
                        </button>
                      )}

                      {item.saved && data?.sql && (
                        proposeState === "sent" ? (
                          <div className="px-2.5 py-1.5 text-[12px] text-muted" data-testid={`proposed-${item.id}`}>
                            Proposed for review
                          </div>
                        ) : (
                          <button
                            type="button"
                            role="menuitem"
                            disabled={proposeState === "saving"}
                            onClick={() => {
                              void propose();
                              setMenuOpen(false);
                            }}
                            data-testid={`propose-${item.id}`}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover disabled:opacity-50 cursor-pointer"
                          >
                            <Plus className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
                            <span>{proposeState === "saving" ? "Proposing" : "Propose as shared definition"}</span>
                          </button>
                        )
                      )}
                    </div>

                    {(onChartKind || onResize) && (
                      <div className="space-y-2 border-t border-border/70 px-1 pt-2">
                        {onChartKind && (
                          <div className="space-y-1">
                            <div className="flex items-center justify-between gap-2">
                              <span className="text-[11px] font-medium uppercase tracking-[0.04em] text-faint">Chart type</span>
                              {extraKinds.length > 0 && (
                                <button
                                  type="button"
                                  onClick={() => setShowAllChartKinds((v) => !v)}
                                  className="text-[11px] font-medium text-accent hover:underline cursor-pointer"
                                >
                                  {showAllChartKinds ? "Fewer" : `+${extraKinds.length} more`}
                                </button>
                              )}
                            </div>
                            <div className="flex flex-wrap gap-1">
                              {shownKinds.map((opt) => {
                                const active = resolvedChartKind === opt.kind;
                                return (
                                  <button
                                    key={opt.kind}
                                    type="button"
                                    aria-pressed={active}
                                    onClick={() => {
                                      onChartKind(opt.kind);
                                      setMenuOpen(false);
                                    }}
                                    data-testid={`tile-chart-kind-${item.id}-${opt.kind}`}
                                    className={cn(
                                      "h-6 rounded border px-1.5 text-[11px] font-medium transition-colors cursor-pointer",
                                      active ? "border-fg bg-fg text-bg" : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
                                    )}
                                  >
                                    {opt.label}
                                  </button>
                                );
                              })}
                            </div>
                          </div>
                        )}
                        {onResize && (
                        <div className="flex items-center justify-between">
                          <span className="text-[11px] font-medium uppercase tracking-[0.04em] text-faint">Width</span>
                          <div className="inline-flex items-center gap-0.5 rounded-md border border-border bg-bg p-0.5">
                            {BENTO_SIZE_OPTIONS.map((opt) => (
                              <button
                                key={opt.size}
                                type="button"
                                aria-pressed={effectiveSize === opt.size}
                                onClick={() => {
                                  onResize(opt.size);
                                  setMenuOpen(false);
                                }}
                                className={cn(
                                  "h-5 rounded px-1.5 text-[11px] font-medium cursor-pointer",
                                  effectiveSize === opt.size ? "bg-fg text-bg" : "text-muted hover:text-fg",
                                )}
                              >
                                {opt.short}
                              </button>
                            ))}
                          </div>
                        </div>
                        )}
                        {onHeightResize && (
                          <div className="flex items-center justify-between">
                            <span className="text-[11px] font-medium uppercase tracking-[0.04em] text-faint">Height</span>
                            <div className="inline-flex items-center gap-0.5 rounded-md border border-border bg-bg p-0.5">
                              {BENTO_HEIGHT_OPTIONS.map((opt) => (
                                <button
                                  key={opt.height}
                                  type="button"
                                  aria-pressed={(effectiveHeight ?? "standard") === opt.height}
                                  onClick={() => {
                                    onHeightResize(opt.height);
                                    setMenuOpen(false);
                                  }}
                                  className={cn(
                                    "h-5 rounded px-1.5 text-[11px] font-medium cursor-pointer",
                                    (effectiveHeight ?? "standard") === opt.height ? "bg-fg text-bg" : "text-muted hover:text-fg",
                                  )}
                                >
                                  {opt.label}
                                </button>
                              ))}
                            </div>
                          </div>
                        )}
                      </div>
                    )}

                    <div className="border-t border-border/70 pt-1">
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            if (pinToHome({ type: /^measure_/.test(item.id) ? "kpi" : "insight", insight: item.id, title: item.title })) {
                              setPinnedHome(true);
                              setPinToast(true);
                              window.setTimeout(() => setPinToast(false), 3200);
                            }
                            setMenuOpen(false);
                          }}
                          className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-fg transition-colors hover:bg-hover cursor-pointer"
                          data-testid={`tile-pin-home-${item.id}`}
                        >
                          <Pin className={cn("size-3.5", pinnedHome ? "text-ok" : "text-muted")} strokeWidth={2} aria-hidden />
                          <span>{pinnedHome ? "Pinned to Home" : "Pin to Home"}</span>
                        </button>
                        {item.saved ? (
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => {
                              setMenuOpen(false);
                              void remove();
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-late transition-colors hover:bg-hover cursor-pointer"
                          >
                            <EyeOff className="size-3.5" strokeWidth={2} aria-hidden />
                            <span>Remove</span>
                          </button>
                        ) : onRemoveFromCanvas ? (
                          <button
                            type="button"
                            role="menuitem"
                            onClick={() => {
                              setMenuOpen(false);
                              onRemoveFromCanvas();
                            }}
                            className="flex w-full items-center gap-2 rounded-lg px-2.5 py-1.5 text-left text-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
                          >
                            <EyeOff className="size-3.5" strokeWidth={2} aria-hidden />
                            <span>Remove from My charts</span>
                          </button>
                        ) : null}
                      </div>
                      </div>
                    );
                    return typeof document !== "undefined" ? createPortal(popover, document.body) : popover;
                  })()}
              </div>
            )}
          </div>
        </div>

        {/* Customize Layout Row */}
        {arrange && (
          <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-2" data-testid={`arrange-${item.id}`}>
            <span className="text-[12px] text-muted">Drag handle to reorder or resize from corner</span>
            <div className="flex flex-wrap items-center gap-1.5">
              <button type="button" className={quiet} disabled={!arrange.up} onClick={arrange.up} aria-label={`Move ${item.title} up`}>
                <span className="inline-flex items-center gap-1">
                  <ArrowUp className="size-3" aria-hidden />
                  Up
                </span>
              </button>
              <button type="button" className={quiet} disabled={!arrange.down} onClick={arrange.down} aria-label={`Move ${item.title} down`}>
                <span className="inline-flex items-center gap-1">
                  <ArrowDown className="size-3" aria-hidden />
                  Down
                </span>
              </button>
              <button type="button" className={quiet} onClick={arrange.off} aria-label={`Take ${item.title} off your dashboard`}>
                <span className="inline-flex items-center gap-1">
                  <EyeOff className="size-3" aria-hidden />
                  Remove from dashboard
                </span>
              </button>
            </div>
          </div>
        )}

        {infoOpen && data?.about && !data.not_measurable && (
          <p className="rounded-lg bg-bg px-3 py-2 text-[12.5px] leading-5 text-muted" data-testid={`takeaway-${item.id}`}>
            {data.about}
          </p>
        )}
      </header>

      {item.saved && scheduleOpen && (
        <div className="border-t border-border/60 pt-2">
          <ScheduleControl item={item} columns={data?.columns} />
        </div>
      )}

      {error ? (
        <LoadProblem message={tileError(error)} busy={noticeKind(error) === "busy"} onRetry={retry} />
      ) : !near && !fed && !data ? (
        <div className="h-52" data-testid={`unread-${item.id}`} />
      ) : !data ? (
        <div className="min-h-52" aria-busy>
          <ChartSkeleton />
          <Pending label={preparing ? "Preparing chart..." : "Reading"} limit={90_000} onRetry={retry} bars={0} />
        </div>
      ) : !inView ? (
        <div style={{ height: drawnHeight.current }} data-testid={`undrawn-${item.id}`} aria-hidden />
      ) : (
        <div ref={body} className="flex flex-1 flex-col gap-3">
          {data.not_measurable && (
            <p className="text-[13px] text-muted" data-testid={`unmeasurable-${item.id}`}>
              {data.not_measurable}
            </p>
          )}
          {!data.not_measurable && (data.rows?.length ?? 0) > 0 && <CombinedTotal item={item} data={data} />}
          {data.not_measurable ? null : (data.rows?.length ?? 0) === 0 && totalPoints === 0 ? (
            <EmptyChartNotice
              advanced={advanced}
              item={item}
              data={data}
              filtered={filtered}
              onResetFilters={() => {
                setFiltered(false);
                retry();
              }}
              onInspectQuery={() => preserveScroll(() => setGlassBoxOpen(true))}
            />
          ) : isPureKpiCard && kpi ? (
            <div key={`kpi-${chartKindOverride ?? "default"}`} className="chart-view-swap">
              <KpiCardBody kpi={kpi} title={item.title} />
            </div>
          ) : effectiveOwn?.kind === "kpi" && view === "chart" ? (
            <div key={`own-kpi-${chartKindOverride ?? "default"}`} className="chart-view-swap">
              <KpiCardBody kpi={effectiveOwn.kpi} title={item.title} />
            </div>
          ) : effectiveOwn?.kind === "chart" && view === "chart" ? (
            <div key={`own-${chartKindOverride ?? "default"}`} className="chart-view-swap space-y-2.5">
              {effectiveOwn.kpi && effectiveOwn.drawn.kind !== "kpi" && (
                <KpiCardBody kpi={effectiveOwn.kpi} title={item.title} compact />
              )}
              {effectiveOwn.drawn.kind === "kpi" && (effectiveOwn.drawn.panels?.length ?? 0) >= 2 ? (
                <MultiCurrencyKpiGrid chart={effectiveOwn.drawn} title={item.title} />
              ) : (
                <div
                  className={cn(
                    "pt-1 pb-0.5 [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:[paint-order:stroke] [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:stroke-bg [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:[stroke-width:4px] [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:-translate-y-1",
                    (effectiveOwn.drawn.panels?.length ?? 0) >= 2 && "max-xl:[&_[data-chart-kind]_div.grid]:grid-cols-1",
                    chartBoxClass,
                  )}
                  data-testid={`chart-body-${item.id}`}
                >
                  <AnswerCharts charts={[countBars(effectiveOwn.drawn, item.id)]} caption={false} hideFooter />
                </div>
              )}
            </div>
          ) : effectiveDrawn && view === "chart" && effectiveDrawn.kind !== "table" ? (
            <div key={`drawn-${chartKindOverride ?? "default"}`} className="chart-view-swap space-y-2.5">
              {showCompactKpiStrip && kpi && <KpiCardBody kpi={kpi} title={item.title} compact />}
              {effectiveDrawn.kind === "kpi" && (effectiveDrawn.panels?.length ?? 0) >= 2 ? (
                <MultiCurrencyKpiGrid chart={effectiveDrawn} title={item.title} />
              ) : (
                <div
                  className={cn(
                    "pt-1 pb-0.5 [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:[paint-order:stroke] [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:stroke-bg [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:[stroke-width:4px] [&_svg[data-chart-svg]:not([data-horizontal])_text.chart-value]:-translate-y-1",
                    (effectiveDrawn.panels?.length ?? 0) >= 2 && "max-xl:[&_[data-chart-kind]_div.grid]:grid-cols-1",
                    all ? "max-h-[28rem] overflow-y-auto" : chartBoxClass,
                  )}
                  data-testid={`chart-body-${item.id}`}
                >
                  <AnswerCharts charts={[countBars(all ? effectiveDrawn : topOf(effectiveDrawn), item.id)]} caption={false} hideFooter />
                </div>
              )}
            </div>
          ) : (
            <div key={`table-${chartKindOverride ?? "default"}`} className="chart-view-swap">
              <Rows data={data} />
            </div>
          )}

          {/* Genie Quick Follow-Up Chips & Glass-Box Trigger Strip */}
          {!arrange && !data.not_measurable && (
            <div
              className="flex flex-wrap items-center gap-1.5 pt-0.5"
              role="group"
              aria-label={`Quick actions for ${item.title}`}
              data-testid={`tile-genie-chips-${item.id}`}
            >
              <button
                type="button"
                aria-expanded={glassBoxOpen}
                onClick={() => preserveScroll(() => setGlassBoxOpen((v) => !v))}
                data-testid={`tile-how-calc-${item.id}`}
                className={cn(
                  "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                  glassBoxOpen
                    ? "border-fg bg-fg text-bg"
                    : "border-border/80 bg-surface/60 text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
                )}
              >
                <HelpCircle className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                <span>How it&apos;s calculated</span>
              </button>
              <button
                type="button"
                onClick={() =>
                  preserveScroll(() => {
                    if (hasMeasureWhy) {
                      setWhyOpen((v) => !v);
                    } else {
                      setOpen(true);
                      setSqlDirect(false);
                      setQueuedFollowUp(`Explain the top driver behind "${item.title}"`);
                    }
                  })
                }
                data-testid={`tile-chip-driver-${item.id}`}
                className={cn(
                  "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                  whyOpen
                    ? "border-accent bg-accent-soft text-accent"
                    : "border-border/80 bg-surface/60 text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
                )}
              >
                <span>Explain top driver</span>
              </button>
              {(data.rows?.length ?? 0) > 0 && (
                <button
                  type="button"
                  onClick={() =>
                    preserveScroll(() => {
                      if (effectiveDrawn || effectiveOwn?.kind === "chart") {
                        setView((v) => (v === "table" ? "chart" : "table"));
                      } else {
                        setGlassBoxOpen(true);
                      }
                    })
                  }
                  data-testid={`tile-chip-rows-${item.id}`}
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                    view === "table"
                      ? "border-accent bg-accent-soft text-accent"
                      : "border-border/80 bg-surface/60 text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
                  )}
                >
                  <span>{view === "table" ? "Back to chart" : "Show underlying rows"}</span>
                </button>
              )}
              {tileCurrency.isMonetary && (
                <button
                  type="button"
                  aria-pressed={compareMode === "currency"}
                  onClick={() => preserveScroll(() => setCompareMode((m) => (m === "currency" ? null : "currency")))}
                  data-testid={`tile-chip-fx-${item.id}`}
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                    compareMode === "currency"
                      ? "border-accent bg-accent-soft text-accent"
                      : "border-border/80 bg-surface/60 text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
                  )}
                >
                  <span>Compare CAD vs USD</span>
                </button>
              )}
              {totalPoints >= 2 && (
                <button
                  type="button"
                  aria-pressed={compareMode === "benchmark"}
                  onClick={() => preserveScroll(() => setCompareMode((m) => (m === "benchmark" ? null : "benchmark")))}
                  data-testid={`tile-chip-benchmark-${item.id}`}
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                    compareMode === "benchmark"
                      ? "border-accent bg-accent-soft text-accent"
                      : "border-border/80 bg-surface/60 text-muted hover:border-border-strong hover:bg-hover hover:text-fg",
                  )}
                >
                  <span>Benchmark</span>
                </button>
              )}
              <Link
                prefetch={false}
                href={buildDrillDownAskHref(item, data, { advanced })}
                onClick={() =>
                  portToAsk(
                    insightTilePortPayload(
                      { id: item.id, title: item.title, group: item.group },
                      data,
                      { autoSubmit: true, matchQuery: `Analyze "${item.title}": explain the top drivers and underlying records` },
                    ),
                  )
                }
                data-testid={`tile-chip-ask-${item.id}`}
                className="inline-flex h-6 items-center gap-1 rounded-md border border-border/80 bg-surface/60 px-2 text-[11px] font-medium text-accent transition-colors hover:border-border-strong hover:bg-hover"
              >
                <span>Drill down in Ask</span>
                <ArrowUpRight className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              </Link>
            </div>
          )}

          {compareMode && !arrange && !data.not_measurable && (
            <BenchmarkCompareStrip
              item={item}
              data={data}
              mode={compareMode}
              onClose={() => setCompareMode(null)}
            />
          )}

          {glassBoxOpen && !arrange && !data.not_measurable && (
            <GlassBoxInspector
              advanced={advanced}
              item={item}
              data={data}
              headlineValue={kpi?.rawValue ?? null}
              filtered={filtered}
              onResetFilters={
                filtered
                  ? () => {
                      setFiltered(false);
                      retry();
                    }
                  : undefined
              }
              onOpenTable={() =>
                preserveScroll(() => {
                  setView("table");
                  setGlassBoxOpen(false);
                })
              }
              onExplainDriver={(prompt) =>
                preserveScroll(() => {
                  setOpen(true);
                  setSqlDirect(false);
                  setQueuedFollowUp(prompt);
                })
              }
              onApplyInlineFilters={({ prompt }) =>
                preserveScroll(() => {
                  setOpen(true);
                  setSqlDirect(false);
                  setQueuedFollowUp(prompt);
                })
              }
              onRefresh={() => {
                setFiltered(false);
                retry();
              }}
              refreshing={refreshing}
            />
          )}

          {excludedNotes(data.excluded).map((x) => (
            <p key={x.parameter} className="text-[12px] text-muted" data-testid={`excluded-${item.id}-${x.parameter}`}>
              {x.text}
            </p>
          ))}

          {(item.fixed_dates || filtered) && (
            <p className="flex flex-wrap items-center gap-x-2 text-[12px] text-muted">
              {item.fixed_dates && <span data-testid={`fixed-${item.id}`}>Dates fixed when pinned: {item.fixed_dates}</span>}
              {filtered && <span data-testid={`filtered-${item.id}`}>Your filters (not saved)</span>}
            </p>
          )}

          {/* Multi-dimension Why? attribution panel */}
          {hasMeasureWhy && whyOpen && (
            <div className="rounded-lg border border-border/70 bg-bg/70 p-3" data-testid={`why-panel-${item.id}`}>
              <WhyDidItChange
                id={item.id}
                testId={`why-${item.id}`}
                autoStart
                currency={data?.drawn?.currency ?? null}
              />
            </div>
          )}

          {/* Quiet 1-Line Studio Footer: hidden during Customize mode so S/M/L/Full never collides with Details / Show all */}
          {!arrange && (() => {
            const chartForControls =
              (effectiveDrawn && effectiveDrawn.kind !== "table" ? effectiveDrawn : null) ??
              (effectiveOwn?.kind === "chart" ? effectiveOwn.drawn : null);
            const hasChartView = Boolean(!data.not_measurable && (chartForControls || (data.drawn && data.drawn.kind !== "table")));
            const exportChart = chartForControls ?? (data.drawn && data.drawn.kind !== "table" ? data.drawn : null);
            return (
          <footer className="tile-foot mt-auto flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-2.5 pr-7" title={asOfTitle}>
            <div className="foot-l flex flex-wrap items-center gap-1.5 text-[12px] text-faint tabular-nums">
              {advanced && data.sql && (
                <button
                  type="button"
                  aria-expanded={open && sqlDirect}
                  onClick={toggleSqlInspector}
                  data-testid={`sql-trigger-${item.id}`}
                  className={cn(
                    "inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-[12px] font-medium transition-colors hover:bg-hover hover:text-fg cursor-pointer",
                    open && sqlDirect ? "bg-surface-2 text-fg" : "text-muted",
                  )}
                  title="Show governed SQL query"
                >
                  <Code2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                  SQL
                </button>
              )}
              {hasChartView && (
                <div
                  role="group"
                  aria-label={`View mode for ${item.title}`}
                  data-testid={`tile-view-toggle-${item.id}`}
                  className="inline-flex h-6 items-center rounded-md border border-border bg-bg p-0.5"
                >
                  <button
                    type="button"
                    aria-pressed={view === "chart"}
                    onClick={() => preserveScroll(() => setView("chart"))}
                    className={cn(
                      "inline-flex h-5 items-center gap-1 rounded px-1.5 text-[11.5px] font-medium transition-colors cursor-pointer",
                      view === "chart" ? "bg-surface-2 text-fg" : "text-muted hover:text-fg",
                    )}
                    title="Chart view"
                  >
                    <BarChart3 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    <span>Chart</span>
                  </button>
                  <button
                    type="button"
                    aria-pressed={view === "table"}
                    onClick={() => preserveScroll(() => setView("table"))}
                    className={cn(
                      "inline-flex h-5 items-center gap-1 rounded px-1.5 text-[11.5px] font-medium transition-colors cursor-pointer",
                      view === "table" ? "bg-surface-2 text-fg" : "text-muted hover:text-fg",
                    )}
                    title="Table view"
                  >
                    <Table2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                    <span>Table</span>
                  </button>
                </div>
              )}
              {exportChart && !data.not_measurable && (
                <span className="foot-export inline-flex items-center">
                  <ChartSaves
                    chart={all ? exportChart : topOf(exportChart)}
                    figure={here}
                    label="Export"
                    align="left"
                    includeEmail
                    question={item.title}
                  />
                </span>
              )}
              {footerMeta.length > 0 && (
                <span className="foot-meta ml-1 inline-flex flex-wrap items-center gap-x-2 gap-y-0.5">
                  {footerMeta.map((meta, idx) => (
                    <span key={idx} className="inline-flex items-center gap-2">
                      {idx > 0 && <span className="h-3 w-px bg-border" aria-hidden />}
                      <span>{meta}</span>
                    </span>
                  ))}
                </span>
              )}
            </div>
            <div className="foot-r flex flex-wrap items-center gap-1">
              {isCut && view === "chart" && (
                <button
                  type="button"
                  className="foot-all inline-flex h-6 items-center rounded-md px-1.5 text-[11.5px] font-medium text-accent hover:bg-hover cursor-pointer"
                  onClick={() => preserveScroll(() => setAll((a) => !a))}
                >
                  {all ? (isTimeSeries ? `Show last ${TOP}` : `Show top ${TOP}`) : `Show all ${totalPoints}`}
                </button>
              )}
              {!data.not_measurable && (
                <button
                  type="button"
                  data-testid={`tile-quick-research-${item.id}`}
                  onClick={() => preserveScroll(() => {
                    setResearchInitialMode("why");
                    setOpen(true);
                    setSqlDirect(false);
                  })}
                  title="Why it moved, what looks unusual, and where it is heading"
                  className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <Sparkles className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                  <span>Explain</span>
                </button>
              )}
              {advanced && data.sql && !data.not_measurable && (
                <button
                  type="button"
                  data-testid={`tile-quick-sql-${item.id}`}
                  onClick={() => preserveScroll(() => {
                    setOpen(true);
                    setSqlDirect(true);
                  })}
                  title="Inspect SQL and how this is calculated"
                  className="inline-flex h-6 items-center gap-1 rounded-md px-1.5 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
                >
                  <Code2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                  <span>SQL</span>
                </button>
              )}
              <Link
                prefetch={false}
                href={`/ask?q=${encodeURIComponent(askAbout(item.title))}`}
                onClick={() =>
                  portToAsk(
                    insightTilePortPayload(
                      { id: item.id, title: item.title, group: item.group },
                      data ?? undefined,
                      { autoSubmit: true, matchQuery: askAbout(item.title) },
                    ),
                  )
                }
                aria-label="Ask about this"
                title="Ask about this chart"
                className="foot-ask inline-flex h-6 items-center rounded-md px-1.5 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg"
              >
                Ask
              </Link>
              <button
                type="button"
                className="inline-flex h-6 items-center rounded-md px-1.5 text-[12px] font-medium text-muted hover:bg-hover hover:text-fg cursor-pointer"
                aria-expanded={open}
                onClick={() => preserveScroll(() => {
                  setOpen((o) => !o);
                  setSqlDirect(false);
                })}
              >
                {open ? "Hide details" : "Details"}
              </button>
              {proposeState === "sent" && (
                <span className="px-1.5 text-[11.5px] text-ok" data-testid={`proposed-${item.id}`}>Proposed for review</span>
              )}
              {proposeState === "failed" && proposeProblem && <span className="text-[11.5px] text-muted" role="alert">{proposeProblem}</span>}
              <button
                type="button"
                aria-label="Refresh"
                title="Refresh"
                onClick={() => { setFiltered(false); retry(); }}
                className="foot-refresh inline-flex size-6 items-center justify-center rounded-md text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <RotateCw className={cn("size-3", refreshing && "animate-spin")} strokeWidth={2} aria-hidden />
                <span className="sr-only">Refresh</span>
              </button>
            </div>
          </footer>
            );
          })()}

          {/* Details / Plain-English Definition, Deep Research, Follow-up, Data Table & Collapsible Technical SQL/Lineage */}
          {open && (() => {
            const plainDefinition =
              (item.measure && typeof item.measure === "object" && item.measure.definition)
                ? item.measure.definition.trim()
                : "";
            const rawAbout = (data.about ?? "").trim();
            const showAbout = Boolean(
              !infoOpen &&
              rawAbout &&
              !data.not_measurable &&
              (!plainDefinition || !rawAbout.toLowerCase().startsWith(plainDefinition.toLowerCase().slice(0, 48))),
            );
            const checkedObj = (data as InsightResult & { checked?: { status: string; says: string } | null }).checked ?? null;
            const hasChecked = Boolean(checkedObj && ["reconciles", "differs"].includes(checkedObj.status));
            return (
            <div className="space-y-3 border-t border-border/60 pt-3" data-testid="insight-definition">
              {/* Clean plain-English summary without raw version hashes or duplicated text */}
              {(plainDefinition || showAbout) && (
                <div className="space-y-1 text-[12.5px] leading-5 text-muted">
                  {plainDefinition && (
                    <p className="text-fg/90">
                      {plainDefinition}
                      {item.measure?.owner ? (
                        <>
                          {" "}
                          <span className="ml-1 text-[11.5px] text-faint">
                            ({item.measure.owner}{asOfDate ? ` · As of ${formatDate(asOfDate, { short: true })}` : ""})
                          </span>
                        </>
                      ) : null}
                    </p>
                  )}
                  {showAbout && <p>{rawAbout}</p>}
                </div>
              )}

              {/* Deep Research (Why? / Forecast / Anomalies) + Accuracy Feedback */}
              {!data.not_measurable && (
                <DeepResearchPanel
                  item={item}
                  data={data}
                  initialMode={researchInitialMode}
                  hasMeasureWhy={hasMeasureWhy}
                  onAskPrompt={(prompt) => setQueuedFollowUp(prompt)}
                  onPreserveScroll={preserveScroll}
                />
              )}

              {/* Conversational Multi-Turn Follow-up Refinement Bar */}
              {!data.not_measurable && (
                <TileFollowUpBar
                  item={item}
                  data={data}
                  dimensions={measureDimensions}
                  onPinned={onRemoved}
                  externalPrompt={queuedFollowUp}
                  onConsumedExternal={() => setQueuedFollowUp(null)}
                  hideWhyChip
                />
              )}

              {data.drawn && !sqlDirect && <Rows data={data} />}

              {/* Explicit Collapsible Technical SQL & Lineage Drawer (raw SQL, version hash, Postgres filters, reconciliation check): builders only */}
              {advanced && <div className="rounded-lg border border-border/70 bg-surface/35">
                <button
                  type="button"
                  aria-expanded={techLineageOpen}
                  onClick={() => preserveScroll(() => setTechLineageOpen((v) => !v))}
                  data-testid={`technical-lineage-toggle-${item.id}`}
                  className="flex w-full items-center justify-between gap-2 px-3 py-2 text-left text-[12px] font-medium text-muted transition-colors hover:text-fg cursor-pointer"
                >
                  <span className="inline-flex items-center gap-1.5">
                    <Code2 className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                    <span>Technical SQL &amp; lineage</span>
                  </span>
                  <ChevronDown
                    className={cn("size-3.5 shrink-0 text-faint transition-transform", techLineageOpen && "rotate-180")}
                    strokeWidth={2}
                    aria-hidden
                  />
                </button>
                {techLineageOpen && (
                  <div className="space-y-3 border-t border-border/60 p-3" data-testid={`technical-lineage-body-${item.id}`}>
                    {item.measure && typeof item.measure === "object" && (item.measure.name || item.measure.definition) && (
                      <div className="text-[12px] leading-5 text-muted [&_dl]:text-[12px] [&_[data-testid='verified-measure-badge']]:hidden">
                        <DefinitionLines definitions={[item.measure]} testId={`measure-definition-${item.id}`} />
                      </div>
                    )}
                    <SqlLineageInspector
                      item={item}
                      data={data}
                      sqlExpandedDefault={sqlDirect}
                      onRefresh={() => {
                        setFiltered(false);
                        retry();
                      }}
                      refreshing={refreshing}
                    />
                    {hasChecked && checkedObj && (
                      <p
                        className={cn("text-[12px]", checkedObj.status === "differs" ? "text-late" : "text-muted")}
                        data-testid={`checked-${item.id}`}
                      >
                        Checked: {tidyNumbers(checkedObj.says ?? "")}
                      </p>
                    )}
                    {work && (
                      <ShowWork
                        key={round}
                        work={work}
                        testId={`insight-work-${item.id}`}
                        read={async (edits) => {
                          setData(await readInsightFiltered(item.id, edits));
                          setFiltered(true);
                        }}
                        onReset={() => {
                          setFiltered(false);
                          retry();
                        }}
                      />
                    )}
                  </div>
                )}
              </div>}

              {onSetTrigger && (
                <div className="flex items-center justify-end border-t border-border/60 pt-2 pr-7">
                  <button
                    type="button"
                    onClick={onSetTrigger}
                    data-testid={`details-trigger-${item.id}`}
                    className="inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                  >
                    <Bell className="size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                    Set alert or trigger
                  </button>
                </div>
              )}
            </div>
            );
          })()}
        </div>
      )}

      {/* Corner Drag-to-Resize Handle (pointer-only, separated cleanly from tile-foot via pr-7) */}
      {onResize && (
        <>
          {resizingNow && (
            <div
              className="pointer-events-none absolute right-3 bottom-3 z-20 inline-flex items-center gap-2 rounded-lg border border-border-strong bg-bg px-2.5 py-1 text-[11.5px] font-medium text-fg shadow-md tabular-nums"
              data-testid={`resize-preview-${item.id}`}
            >
              <span>{formatResizeBadge(effectiveSize, effectiveHeight).replace(/\s*\u00b7\s*/g, " / ")}</span>
              <span className="h-3 w-px bg-border" aria-hidden />
              <span className="text-muted">{BENTO_SIZE_COLS[effectiveSize]}/12</span>
            </div>
          )}
          <button
            type="button"
            onPointerDown={startPointerResize}
            aria-label={`Drag corner to resize ${item.title}`}
            title="Drag corner to resize width and height"
            data-testid={`resize-handle-${item.id}`}
            className={cn(
              "absolute right-1 bottom-1 inline-flex size-5 touch-none cursor-nwse-resize items-end justify-end rounded p-0.5 text-faint transition-opacity hover:text-fg",
              arrange || resizingNow ? "opacity-100 text-muted" : "opacity-0 group-hover/tile:opacity-85 focus-visible:opacity-100",
            )}
          >
            <svg width="10" height="10" viewBox="0 0 11 11" fill="none" aria-hidden>
              <path d="M10 1.5L1.5 10M10 5.5L5.5 10" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" />
            </svg>
          </button>
        </>
      )}
    </section>
  );
});

const MONITOR_CADENCE: Record<string, string> = {
  hourly: "Hourly schedule",
  daily: "Daily schedule",
  weekly: "Weekly (Mon)",
};

/** What each monitor checks and when, in a crisp single line. */
export function monitorLine(item: InsightInfo): string {
  const when = MONITOR_CADENCE[item.schedule] ?? SCHEDULES.find(([v]) => v === item.schedule)?.[1] ?? "";
  const w = item.watch;
  const notify = item.notify as string | undefined;
  let rule = "";
  if (notify === "crosses" && w) {
    rule = `alerts when ${watchSubject(w)} goes ${w.op} ${w.value}`;
  } else if (notify === "never") {
    rule = "silent on Home";
  } else if (notify === "new_rows") {
    rule = "alerts on new rows";
  } else if (notify === "rows") {
    rule = "alerts when rows appear";
  } else if (notify === "every_run" || notify === "always") {
    rule = "alerts every run";
  } else if (notify === "on_change") {
    rule = "alerts on change";
  }
  if (when && rule) return `${when}, ${rule}`;
  return when || rule || "Scheduled";
}

/** Compact single-line hairline strip for active scheduled monitors (zero rounded-box slop). */
function Monitors({ items }: { items: InsightInfo[] }) {
  const on = items.filter((i) => i.saved && i.schedule);
  if (on.length === 0) return null;
  return (
    <section aria-label="Monitors" className="border-y border-border/80 py-2" data-testid="monitors">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 text-[12.5px]">
        <span className="inline-flex shrink-0 items-center gap-1.5 font-medium text-fg">
          <Bell className="size-3.5 text-muted" strokeWidth={2} aria-hidden />
          Monitors
          <span className="num text-[11.5px] font-normal text-muted">({on.length})</span>
        </span>
        <ul className="flex min-w-0 flex-1 flex-wrap items-center divide-x divide-border/70">
          {on.map((i) => (
            <li key={i.id} className="inline-flex flex-wrap items-baseline gap-x-2 px-3 first:pl-0 last:pr-0">
              <a href={`#insight-${i.id}`} className="font-medium text-fg hover:text-accent hover:underline">{i.title}</a>
              <span className="text-[12px] text-muted">{monitorLine(i)}</span>
              {i.last_run && (
                <span className="text-[11.5px] text-faint tabular-nums">
                  {ago(i.last_run) ?? formatDate(i.last_run, { short: true })}
                </span>
              )}
            </li>
          ))}
        </ul>
      </div>
    </section>
  );
}

type Measure = NonNullable<InsightList["measures"]>[number];

/** Exported helper component for agreed measures list. */
export function Measures({ measures }: { measures: Measure[] }) {
  const [open, setOpen] = useState(false);
  if (measures.length === 0) return null;
  return (
    <section className="rounded-lg border border-border/80 bg-surface/50 p-4 space-y-3" aria-label="Measures">
      <div className="flex items-baseline gap-2">
        <h2 className="flex-1 text-[14.5px] font-semibold">Measures</h2>
        <button type="button" className={quiet} aria-expanded={open} onClick={() => setOpen((o) => !o)}>
          {open ? "Hide" : `Show all ${measures.length}`}
        </button>
      </div>
      <p className="text-[12.5px] text-muted">The agreed definitions behind every figure Ask and these charts give.</p>
      {open && (
        <ul className="divide-y divide-border text-[13px]">
          {measures.map((m) => (
            <li key={m.id} className="space-y-1 py-2.5">
              <div className="flex flex-wrap items-baseline gap-x-2.5">
                <span className="font-medium">{m.name}</span>
                <span className="inline-flex flex-wrap items-center gap-2 text-[12px] text-muted">
                  <span>{m.owner}</span>
                  <span className="h-3 w-px bg-border" aria-hidden />
                  <span>{m.unit}</span>
                  <span className="h-3 w-px bg-border" aria-hidden />
                  <span>from {m.source}</span>
                </span>
              </div>
              <p className="text-muted">{m.definition}</p>
              <p className="text-[12px] text-muted">
                Split by {m.dimensions.join(", ")}. Reads {m.period}.
              </p>
              {m.ask && (
                <Link prefetch={false} href={`/ask?q=${encodeURIComponent(m.ask)}`} className="text-[12px] text-accent hover:underline">
                  {m.ask}
                </Link>
              )}
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

/** Customize bar: lets you reorder, resize, hide/show charts, or reset to standard layout. */
function Customise({
  list,
  hiddenItems,
  editing,
  bentoCustom,
  onToggle,
  onAddBack,
  onReset,
  inHeader,
}: {
  list: InsightList;
  hiddenItems: InsightInfo[];
  editing: boolean;
  bentoCustom: boolean;
  onToggle: () => void;
  onAddBack: (item: InsightInfo) => void;
  onReset: () => void;
  inHeader?: boolean;
}) {
  const [find, setFind] = useState("");
  const q = find.trim().toLowerCase();
  const shownHidden = q ? hiddenItems.filter((h) => `${h.title} ${h.group}`.toLowerCase().includes(q)) : hiddenItems;
  const anyCustom = Boolean(list.customised || bentoCustom);
  if (inHeader && !editing && !anyCustom && !list.layout_problem) return null;
  return (
    <section className="space-y-3" aria-label="Customize your dashboard" data-testid="customise">
      <div className={cn(
        "flex flex-wrap items-center gap-2.5",
        editing && "rounded-lg border border-border-strong bg-surface/50 px-3.5 py-2.5",
      )}>
        {!inHeader && (
          <button type="button" className={quiet} aria-pressed={editing} onClick={onToggle}>
            {editing ? "Done" : "Customize"}
          </button>
        )}
        {editing && (
          <button
            type="button"
            className={quiet}
            disabled={!anyCustom}
            onClick={onReset}
            data-testid="reset-bento-layout"
          >
            <span className="inline-flex items-center gap-1.5">
              <RotateCcw className="size-3.5" aria-hidden />
              Reset to the standard dashboard
            </span>
          </button>
        )}
        {!editing && anyCustom && (
          <>
            <span className="text-[12.5px] text-muted">Custom layout active</span>
            <button type="button" className={quiet} onClick={onReset} data-testid="reset-bento-layout">
              Back to the standard dashboard
            </button>
          </>
        )}
        {editing && (
          <span className="text-[12.5px] text-muted">
            Drag any tile handle to reorder, drag corners or pick S / M / L / Full width, or remove tiles below.
          </span>
        )}
      </div>
      {list.layout_problem && <p className="text-[13.5px] text-muted" role="status" data-testid="layout-problem">{list.layout_problem}</p>}
      {editing && (
        <div className="space-y-2 rounded-lg border border-border/80 bg-surface/50 p-4" data-testid="hidden-charts">
          <div className="flex flex-wrap items-center gap-3">
            <h2 className="flex-1 text-[14.5px] font-semibold">Add a chart ({hiddenItems.length})</h2>
            {hiddenItems.length > 0 && (
              <input
                type="search"
                value={find}
                onChange={(e) => setFind(e.target.value)}
                placeholder="Search the charts you took off"
                aria-label="Search the charts you took off"
                className="h-8 w-72 max-w-full rounded-md border border-control bg-bg px-3 text-[13px]"
              />
            )}
          </div>
          {hiddenItems.length === 0 ? (
            <p className="text-[13px] text-muted">None. Remove a chart from your dashboard and it waits here to be added back.</p>
          ) : shownHidden.length === 0 ? (
            <p className="text-[13px] text-muted">No chart matches that.</p>
          ) : (
            <ul className="divide-y divide-border border-y border-border">
              {shownHidden.map((h) => (
                <li key={h.id} className="flex items-center gap-3 py-2 text-[13.5px]">
                  <span className="flex-1">{h.title}<span className="pl-2 text-[12.5px] text-muted">{h.group}</span></span>
                  <button type="button" className={quiet} aria-label={`Add ${h.title} back`} onClick={() => onAddBack(h)}>
                    Add
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      )}
    </section>
  );
}

export type InsightsTab = "dashboard" | "agent" | "benchmarks" | "ontology" | "monitors";
/** The builder's tools, one "Advanced" tab for the owner and Team readers (pilot 12-02). */
const ADVANCED_TABS: readonly InsightsTab[] = ["benchmarks", "ontology", "monitors"];
/** The Advanced tabs that show SQL or source tables: for the owner and Team readers only. */
const BUILDER_ONLY_TABS: readonly InsightsTab[] = ["benchmarks", "ontology"];
const ADVANCED_TAB_LABELS: readonly [InsightsTab, string][] = [
  ["benchmarks", "Accuracy checks"],
  ["ontology", "Definitions"],
  ["monitors", "Alerts"],
];
/** What the tab in view is for, in one plain line, and how to add to it. */
export function tabHelp(tab: InsightsTab, mine: boolean): string {
  if (tab === "agent") return "Agent mode: ask a why or what-next question and it looks at the numbers several ways, then writes a short report.";
  if (tab === "benchmarks") return "Questions with known answers, run against the data to catch a wrong number before anyone relies on it.";
  if (tab === "ontology") return "How each number is worked out and which records it reads.";
  if (tab === "monitors") return "Rules that tell you when a number crosses a line you set. Add one with New alert.";
  return mine
    ? "The charts you keep, read fresh from your systems. Add one from All charts with Add a chart, or ask for a new one below."
    : "Every chart the Workbench can draw, by area. Add any of them to My charts.";
}

interface ActivePointerDrag {
  id: string;
  title: string;
  x: number;
  y: number;
  targetId: string | null;
}

export function InsightsDashboard({
  list,
  onChanged,
  feed,
  streaming,
  onArrange,
  editing: controlledEditing,
  onEditingChange,
  roles,
  initialFocusId,
  portRequest = false,
}: {
  /** The reader's work roles: they choose the starting canvas until the reader arranges their own. */
  roles?: string[];
  list: InsightList;
  onChanged: () => void;
  feed?: Record<string, TileEntry>;
  streaming?: boolean;
  onArrange?: (order: string[], hidden: string[]) => void;
  editing?: boolean;
  onEditingChange?: (next: boolean) => void;
  initialFocusId?: string | null;
  portRequest?: boolean;
}) {
  const tabsGlass = useGlass<HTMLDivElement>({ bezel: 10, depth: 30, blur: 3.5, saturate: 1.9, legible: 0, bright: 1.04, dispersion: 0.04 });
  const [localEditing, setLocalEditing] = useState(false);
  const editing = controlledEditing ?? localEditing;
  const toggleEditing = () => {
    const next = !editing;
    if (onEditingChange) onEditingChange(next);
    else setLocalEditing(next);
  };

  const [requestedTab, setActiveTab] = useState<InsightsTab>("dashboard");
  const [libraryOpen, setLibraryOpen] = useState(false);
  const { state: authState } = useAuth();
  // viewing as someone shows what they see: their Insights has no Advanced tab
  const [viewing, setViewing] = useState(false);
  useEffect(() => {
    setViewing(!!viewingAs());
    return onViewingAs(() => setViewing(!!viewingAs()));
  }, []);
  const advanced = !viewing && authState.status === "signed-in" && isOpsReader(authState.me);
  // Definitions and Accuracy checks show the SQL and the source tables: the owner and Team
  // readers only. Anyone else asking for them (a drawer button, a link) lands on Alerts.
  const activeTab: InsightsTab = !advanced && BUILDER_ONLY_TABS.includes(requestedTab) ? "monitors" : requestedTab;
  const [createInsightOpen, setCreateInsightOpen] = useState(false);
  const [portedTile, setPortedTile] = useState<InsightsPortPayload | null>(null);
  const handledPortRef = useRef(false);

  useEffect(() => {
    if (!portRequest || handledPortRef.current) return;
    handledPortRef.current = true;
    const ported = consumeInsightsPort();
    if (!ported) return;
    setPortedTile(ported);
    setCreateInsightOpen(true);
  }, [portRequest]);
  const [createTriggerOpen, setCreateTriggerOpen] = useState(false);
  const [triggerMeasureName, setTriggerMeasureName] = useState<string | undefined>(undefined);
  const openTriggerFor = useCallback((name?: string) => {
    setTriggerMeasureName(name);
    setCreateTriggerOpen(true);
  }, []);
  const [askOpen, setAskOpen] = useState(false);
  const [decisionBotOpen, setDecisionBotOpen] = useState(false);
  const measureChecks = useMemo(
    () => new Map((list.measures ?? []).flatMap((m) => (m.checked ? [[m.id, m.checked] as const] : []))),
    [list.measures],
  );
  const [genieSpaceOpen, setGenieSpaceOpen] = useState(false);
  const [genieMode, setGenieMode] = useState<GenieMode>(() => loadGenieMode());
  const [sessionInstruction, setSessionInstruction] = useState<string>(() => readStoredSessionInstruction());
  const [inspectTileId, setInspectTileId] = useState<string | null>(null);
  const [queuedAskPrompt, setQueuedAskPrompt] = useState<{ id: number; text: string; mode?: GenieMode } | null>(null);
  const handleGenieModeChange = useCallback((next: GenieMode) => {
    setGenieMode(next);
    saveGenieMode(next);
  }, []);
  const runSampleQuestion = useCallback((question: string) => {
    setAskOpen(true);
    setQueuedAskPrompt({ id: Date.now(), text: question, mode: genieMode });
  }, [genieMode]);
  const handleGeniePrompt = useCallback((prompt: string, mode: GenieMode) => {
    handleGenieModeChange(mode);
    setQueuedAskPrompt({ id: Date.now(), text: prompt, mode });
    if (mode === "agent") {
      setActiveTab("agent");
    } else {
      setAskOpen(true);
    }
  }, [handleGenieModeChange]);
  const dimensionsByMeasure = useMemo(() => {
    const map = new Map<string, string[]>();
    for (const m of list.measures ?? []) {
      if (m.dimensions?.length) map.set(m.id, m.dimensions);
    }
    return map;
  }, [list.measures]);
  const [bento, setBento] = useState<BentoState>(() => loadBentoState());
  const [optimisticItems, setOptimisticItems] = useState<InsightInfo[]>([]);
  const updateBento = useCallback((updater: (prev: BentoState) => BentoState) => {
    setBento((prev) => {
      const next = updater(prev);
      saveBentoState(next);
      return next;
    });
  }, []);

  // Pointer-based drag-to-reorder state (smooth floating chip + live FLIP reordering)
  const [pointerDrag, setPointerDrag] = useState<ActivePointerDrag | null>(null);
  const [liveDragOrder, setLiveDragOrder] = useState<string[] | null>(null);
  const lastSwapAtRef = useRef<number>(0);

  const localHiddenSet = useMemo(() => new Set(bento.hidden), [bento.hidden]);
  const activeOrder = liveDragOrder ?? bento.order;

  const mergedItems = useMemo(() => {
    if (optimisticItems.length === 0) return list.items;
    const existing = new Set(list.items.map((it) => it.id));
    const extras = optimisticItems.filter((it) => !existing.has(it.id));
    return extras.length > 0 ? [...list.items, ...extras] : list.items;
  }, [list.items, optimisticItems]);

  const visibleItems = useMemo(() => {
    const remaining = mergedItems.filter((it) => !localHiddenSet.has(it.id));
    return applyBentoOrder(remaining, activeOrder);
  }, [mergedItems, localHiddenSet, activeOrder]);

  // Curated executive canvas mode when the library spans multiple domains with >8 tiles
  const supportsCuratedCanvas = useMemo(() => {
    if (visibleItems.length <= 8) return false;
    const distinctGroups = new Set(visibleItems.map((it) => groupKey(it)));
    return distinctGroups.size > 1;
  }, [visibleItems]);

  // the reader's work roles (given by the page) pick the starting canvas until they arrange their own
  const effectiveCanvasIds = useMemo(() => {
    if (bento.canvasIds !== undefined) {
      const validIds = new Set(visibleItems.map((it) => it.id));
      return bento.canvasIds.filter((id) => validIds.has(id));
    }
    return roleCanvasIds(roles, visibleItems, DEFAULT_CANVAS_TILES);
  }, [bento.canvasIds, visibleItems, roles]);

  const canvasIdSet = useMemo(() => new Set(effectiveCanvasIds), [effectiveCanvasIds]);
  const canvasItems = useMemo(() => {
    const byId = new Map(visibleItems.map((it) => [it.id, it]));
    const picked = effectiveCanvasIds.map((id) => byId.get(id)).filter((x): x is InsightInfo => Boolean(x));
    return applyBentoOrder(picked, activeOrder);
  }, [visibleItems, effectiveCanvasIds, activeOrder]);

  const canvasBalancedSizes = useMemo(() => {
    const results: Record<string, InsightResult | null | undefined> = {};
    for (const it of canvasItems) {
      results[it.id] = feed?.[it.id]?.result ?? null;
    }
    return balanceCanvasSizes(canvasItems, results, bento.sizes);
  }, [canvasItems, feed, bento.sizes]);

  const combinedHiddenItems = useMemo(() => {
    const byId = new Map<string, InsightInfo>();
    for (const h of list.hidden ?? []) byId.set(h.id, h);
    for (const it of list.items) {
      if (localHiddenSet.has(it.id) && !byId.has(it.id)) byId.set(it.id, it);
    }
    return [...byId.values()];
  }, [list.hidden, list.items, localHiddenSet]);

  const shownIds = useMemo(() => visibleItems.map((i) => i.id), [visibleItems]);
  const serverHiddenIds = useMemo(() => (list.hidden ?? []).map((h) => h.id), [list.hidden]);

  const handleResize = useCallback(
    (id: string, size: BentoSize) => {
      updateBento((prev) => ({
        ...prev,
        sizes: { ...prev.sizes, [id]: size },
      }));
    },
    [updateBento],
  );

  const handleHeightResize = useCallback(
    (id: string, height: BentoHeight) => {
      updateBento((prev) => ({
        ...prev,
        heights: { ...(prev.heights ?? {}), [id]: height },
      }));
    },
    [updateBento],
  );

  const handleChartKind = useCallback(
    (id: string, chartKind: TileChartKind) => {
      updateBento((prev) => ({
        ...prev,
        chartKinds: { ...(prev.chartKinds ?? {}), [id]: chartKind },
      }));
    },
    [updateBento],
  );

  const handleToggleCanvasItem = useCallback(
    (item: InsightInfo) => {
      updateBento((prev) => {
        const current = prev.canvasIds !== undefined
          ? prev.canvasIds
          : roleCanvasIds(roles, visibleItems, DEFAULT_CANVAS_TILES);
        const exists = current.includes(item.id);
        const nextCanvas = exists
          ? current.filter((x) => x !== item.id)
          : [...current, item.id];
        return { ...prev, canvasIds: nextCanvas };
      });
    },
    [updateBento, visibleItems, roles],
  );

  const handleRemoveFromCanvas = useCallback(
    (id: string) => {
      updateBento((prev) => {
        const current = prev.canvasIds !== undefined
          ? prev.canvasIds
          : roleCanvasIds(roles, visibleItems, DEFAULT_CANVAS_TILES);
        return { ...prev, canvasIds: current.filter((x) => x !== id) };
      });
    },
    [updateBento, visibleItems, roles],
  );

  // Clear asks first and can be undone (12-01 walk: one click wiped the canvas, no way back)
  const [clearedCanvas, setClearedCanvas] = useState<{ ids: string[] | undefined } | null>(null);
  const handleClearCanvas = useCallback(() => {
    if (typeof window !== "undefined" && !window.confirm("Take every chart off My charts? You can undo this.")) return;
    setClearedCanvas({ ids: bento.canvasIds });
    updateBento((prev) => ({ ...prev, canvasIds: [] }));
  }, [bento.canvasIds, updateBento]);
  const undoClearCanvas = useCallback(() => {
    if (!clearedCanvas) return;
    const back = clearedCanvas.ids;
    updateBento((prev) => {
      const next = { ...prev };
      if (back === undefined) delete next.canvasIds;
      else next.canvasIds = back;
      return next;
    });
    setClearedCanvas(null);
  }, [clearedCanvas, updateBento]);

  const handleApplyPreset = useCallback(
    (presetIds: readonly string[]) => {
      const valid = new Set(visibleItems.map((it) => it.id));
      const picked = presetIds.filter((id) => valid.has(id));
      if (picked.length > 0) {
        updateBento((prev) => ({ ...prev, canvasIds: picked }));
      }
    },
    [updateBento, visibleItems],
  );

  const handleResetCurated = useCallback(() => {
    updateBento((prev) => {
      const next = { ...prev };
      delete next.canvasIds;
      return next;
    });
  }, [updateBento]);

  const handleHideTile = useCallback(
    (id: string) => {
      if (onArrange) {
        onArrange(
          list.items.map((i) => i.id).filter((x) => x !== id),
          [...serverHiddenIds, id],
        );
      } else {
        updateBento((prev) => ({
          ...prev,
          hidden: prev.hidden.includes(id) ? prev.hidden : [...prev.hidden, id],
        }));
      }
    },
    [list.items, onArrange, serverHiddenIds, updateBento],
  );

  const handleAddBack = useCallback(
    (item: InsightInfo) => {
      const wasLocalHidden = localHiddenSet.has(item.id);
      if (wasLocalHidden) {
        updateBento((prev) => ({
          ...prev,
          hidden: prev.hidden.filter((x) => x !== item.id),
        }));
      }
      if (onArrange && (list.hidden ?? []).some((h) => h.id === item.id)) {
        onArrange(
          [...list.items.map((i) => i.id), item.id],
          (list.hidden ?? []).filter((x) => x.id !== item.id).map((x) => x.id),
        );
      }
    },
    [list.hidden, list.items, localHiddenSet, onArrange, updateBento],
  );

  const handleReset = useCallback(() => {
    clearBentoState();
    setBento(EMPTY_BENTO_STATE);
    if (onArrange) onArrange([], []);
  }, [onArrange]);

  // Smooth FLIP layout animation when tiles reorder or resize
  const gridContainerRef = useRef<HTMLDivElement>(null);
  const flipRectsRef = useRef<Map<string, DOMRect>>(new Map());
  const flipKey = useMemo(
    () => `${JSON.stringify(activeOrder)}|${JSON.stringify(bento.sizes)}|${JSON.stringify(bento.heights ?? {})}|${effectiveCanvasIds.join(",")}`,
    [activeOrder, bento.sizes, bento.heights, effectiveCanvasIds],
  );
  useLayoutEffect(() => {
    const root = gridContainerRef.current;
    if (!root || typeof window === "undefined") return;
    const reduced = typeof window.matchMedia === "function" && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const nodes = Array.from(root.querySelectorAll<HTMLElement>("[data-flip-id]"));
    const nextRects = new Map<string, DOMRect>();
    for (const el of nodes) {
      const id = el.dataset.flipId;
      if (!id) continue;
      const rect = el.getBoundingClientRect();
      if (rect.width === 0 && rect.height === 0) continue;
      nextRects.set(id, rect);
      const prev = flipRectsRef.current.get(id);
      if (prev && !reduced) {
        const dx = prev.left - rect.left;
        const dy = prev.top - rect.top;
        if (Math.abs(dx) > 1 || Math.abs(dy) > 1) {
          el.style.transition = "none";
          el.style.transform = `translate3d(${dx}px, ${dy}px, 0)`;
          requestAnimationFrame(() => {
            el.style.transition = "transform 260ms cubic-bezier(0.22, 1, 0.36, 1)";
            el.style.transform = "translate3d(0, 0, 0)";
            window.setTimeout(() => {
              el.style.transition = "";
              el.style.transform = "";
            }, 280);
          });
        }
      }
    }
    flipRectsRef.current = nextRects;
  }, [flipKey]);

  /** Start smooth pointer-based drag reordering for a tile within `poolIds`. */
  const startPointerDrag = useCallback(
    (item: InsightInfo, poolIds: readonly string[], e: React.PointerEvent<HTMLElement>, syncServerGroup = false) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();

      const startX = e.clientX;
      const startY = e.clientY;
      let started = false;
      let currentOrder = [...poolIds];
      const poolSet = new Set(poolIds);
      let latestTarget: string | null = null;

      const onMove = (ev: PointerEvent) => {
        const dist = Math.hypot(ev.clientX - startX, ev.clientY - startY);
        if (!started) {
          if (dist < 4) return;
          started = true;
          setLiveDragOrder(currentOrder);
        }

        // Hit-test sibling tiles inside the grid container
        const root = gridContainerRef.current;
        let hitId: string | null = null;
        if (root) {
          const candidates = root.querySelectorAll<HTMLElement>("[data-flip-id]");
          for (const el of candidates) {
            const cid = el.dataset.flipId;
            if (!cid || cid === item.id || !poolSet.has(cid)) continue;
            const r = el.getBoundingClientRect();
            if (ev.clientX >= r.left && ev.clientX <= r.right && ev.clientY >= r.top && ev.clientY <= r.bottom) {
              hitId = cid;
              break;
            }
          }
        }
        latestTarget = hitId;

        const now = Date.now();
        if (hitId && hitId !== item.id && now - lastSwapAtRef.current > 130) {
          const reordered = reorderIds(currentOrder, item.id, hitId);
          if (reordered.some((x, idx) => x !== currentOrder[idx])) {
            lastSwapAtRef.current = now;
            currentOrder = reordered;
            setLiveDragOrder(currentOrder);
          }
        }

        setPointerDrag({
          id: item.id,
          title: item.title,
          x: ev.clientX,
          y: ev.clientY,
          targetId: latestTarget,
        });
      };

      const onUp = () => {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        window.removeEventListener("pointercancel", onUp);
        setPointerDrag(null);
        setLiveDragOrder(null);
        if (!started) return;

        const changed = currentOrder.some((x, idx) => x !== poolIds[idx]);
        if (!changed) return;

        if (syncServerGroup && onArrange && latestTarget) {
          const nextGroup = placed(visibleItems, item.id, latestTarget);
          if (nextGroup.some((x, idx) => x !== shownIds[idx])) {
            onArrange(nextGroup, serverHiddenIds);
          }
        }
        updateBento((prev) => ({ ...prev, order: currentOrder }));
      };

      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
      window.addEventListener("pointercancel", onUp);
    },
    [onArrange, serverHiddenIds, shownIds, updateBento, visibleItems],
  );

  const quickDragOf = (it: InsightInfo, poolIds: readonly string[]): QuickDrag => ({
    startPointer: (e) => startPointerDrag(it, poolIds, e, false),
    stepUp: () => {
      const next = moveIdStep(poolIds, it.id, -1);
      if (next.some((x, i) => x !== poolIds[i])) updateBento((prev) => ({ ...prev, order: next }));
    },
    stepDown: () => {
      const next = moveIdStep(poolIds, it.id, 1);
      if (next.some((x, i) => x !== poolIds[i])) updateBento((prev) => ({ ...prev, order: next }));
    },
    dragging: pointerDrag?.id === it.id,
    dragOver: pointerDrag?.targetId === it.id && pointerDrag.id !== it.id,
  });

  const arrangeOf = (it: InsightInfo, poolIds: readonly string[]): Arrange | undefined => {
    if (!editing) return undefined;
    const up = moved(visibleItems, it.id, -1);
    const down = moved(visibleItems, it.id, 1);
    const canUp = up.some((x, i) => x !== shownIds[i]);
    const canDown = down.some((x, i) => x !== shownIds[i]);
    return {
      up: canUp
        ? () => {
            // the canvas draws from this order: keep it whether or not the server keeps one too
            // (12-01 walk: the server saved the move, the canvas kept the old order)
            if (onArrange) onArrange(up, serverHiddenIds);
            updateBento((prev) => ({ ...prev, order: up }));
          }
        : undefined,
      down: canDown
        ? () => {
            if (onArrange) onArrange(down, serverHiddenIds);
            updateBento((prev) => ({ ...prev, order: down }));
          }
        : undefined,
      off: () => handleHideTile(it.id),
      startPointer: (e) => startPointerDrag(it, poolIds, e, true),
      dragging: pointerDrag?.id === it.id,
      dragOver: pointerDrag?.targetId === it.id && pointerDrag.id !== it.id,
    };
  };

  const allGroups = grouped(visibleItems);
  const measureGroups = allGroups.filter(([g]) => /^Measures:\s*/i.test(g));
  const totalMeasures = measureGroups.reduce((n, [, items]) => n + items.length, 0);
  const catalogMeasuresCount = Math.max((list.measures ?? []).length, totalMeasures);
  const categoryOf = (group: string) => normalizeInsightDomain(group);
  const sectionRank = (cat: string) => {
    const idx = DOMAIN_ORDER.indexOf(cat);
    return idx >= 0 ? idx : DOMAIN_ORDER.length;
  };
  const orderedGroups = useMemo(() => {
    // Merge groups that map to the same canonical domain + kind (charts vs governed measures)
    const merged = new Map<string, InsightInfo[]>();
    for (const [g, items] of allGroups) {
      const cat = categoryOf(g);
      const isMeasure = /^Measures:\s*/i.test(g);
      const key = isMeasure ? `Measures: ${cat}` : cat;
      const existing = merged.get(key);
      if (existing) existing.push(...items);
      else merged.set(key, [...items]);
    }
    return [...merged.entries()].sort(([ga], [gb]) => {
      const ra = sectionRank(categoryOf(ga));
      const rb = sectionRank(categoryOf(gb));
      if (ra !== rb) return ra - rb;
      const ma = /^Measures:\s*/i.test(ga) ? 1 : 0;
      const mb = /^Measures:\s*/i.test(gb) ? 1 : 0;
      if (ma !== mb) return ma - mb;
      return ga.localeCompare(gb);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [allGroups]);
  const categories = useMemo(() => {
    const seen = new Map<string, { charts: number; measures: number }>();
    for (const [g, items] of orderedGroups) {
      const cat = categoryOf(g);
      const cur = seen.get(cat) ?? { charts: 0, measures: 0 };
      if (/^Measures:\s*/i.test(g)) cur.measures += items.length;
      else cur.charts += items.length;
      seen.set(cat, cur);
    }
    const keys = [...seen.keys()].sort((a, b) => {
      const ia = DOMAIN_ORDER.indexOf(a);
      const ib = DOMAIN_ORDER.indexOf(b);
      if (ia >= 0 && ib >= 0) return ia - ib;
      if (ia >= 0) return -1;
      if (ib >= 0) return 1;
      return a.localeCompare(b);
    });
    return keys.map((cat) => {
      const counts = seen.get(cat) ?? { charts: 0, measures: 0 };
      return { cat, charts: counts.charts, measures: counts.measures, total: counts.charts + counts.measures };
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [orderedGroups]);
  const [activeCategory, setActiveCategory] = useState<string>(() => {
    if (visibleItems.length <= 8) return "All";
    const distinctGroups = new Set(visibleItems.map((it) => groupKey(it)));
    return distinctGroups.size > 1 ? "Canvas" : "All";
  });
  const ALL_VIEWS_PAGE_SIZE = 16;
  const [allViewsLimit, setAllViewsLimit] = useState(ALL_VIEWS_PAGE_SIZE);
  const [allViewsQuery, setAllViewsQuery] = useState("");
  const [measuresOpen, setMeasuresOpen] = useState(false);
  const [measureQuery, setMeasureQuery] = useState("");
  const measuresRef = useRef<HTMLDivElement>(null);
  const activeMonitorsCount = useMemo(
    () => visibleItems.filter((i) => i.saved && i.schedule).length,
    [visibleItems],
  );
  useEffect(() => {
    setAllViewsLimit(ALL_VIEWS_PAGE_SIZE);
  }, [activeCategory, allViewsQuery]);
  useEffect(() => {
    if (!measuresOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMeasuresOpen(false);
    };
    const onDown = (e: PointerEvent) => {
      if (measuresRef.current && !measuresRef.current.contains(e.target as Node)) {
        setMeasuresOpen(false);
      }
    };
    window.addEventListener("keydown", onKey);
    document.addEventListener("pointerdown", onDown);
    return () => {
      window.removeEventListener("keydown", onKey);
      document.removeEventListener("pointerdown", onDown);
    };
  }, [measuresOpen]);
  const effectiveCategory = activeCategory;
  const allViewsNeedle = allViewsQuery.trim().toLowerCase();
  const visibleGroups = useMemo(() => {
    const byCategory =
      effectiveCategory === "All" || effectiveCategory === "Canvas"
        ? orderedGroups
        : orderedGroups.filter(([g]) => categoryOf(g) === effectiveCategory);
    if (!allViewsNeedle || effectiveCategory === "Canvas") return byCategory;
    return byCategory
      .map(([g, items]) => [
        g,
        items.filter((it) => `${it.title} ${g} ${it.about ?? ""}`.toLowerCase().includes(allViewsNeedle)),
      ] as [string, InsightInfo[]])
      .filter(([, items]) => items.length > 0);
  }, [orderedGroups, effectiveCategory, allViewsNeedle]);
  const filteredAllItems = useMemo(() => {
    const base =
      effectiveCategory === "All" || effectiveCategory === "Canvas"
        ? visibleItems
        : visibleGroups.flatMap(([, items]) => items);
    if (!allViewsNeedle || effectiveCategory === "Canvas") return base;
    return base.filter((it) => `${it.title} ${groupKey(it)} ${it.about ?? ""}`.toLowerCase().includes(allViewsNeedle));
  }, [effectiveCategory, visibleItems, visibleGroups, allViewsNeedle]);
  const paginateAllViews = supportsCuratedCanvas && effectiveCategory !== "Canvas";
  const displayedAllItems = useMemo(
    () => (paginateAllViews ? filteredAllItems.slice(0, allViewsLimit) : filteredAllItems),
    [paginateAllViews, filteredAllItems, allViewsLimit],
  );
  const displayedGroups = useMemo(() => {
    if (!paginateAllViews) return visibleGroups;
    let remaining = allViewsLimit;
    const out: [string, InsightInfo[]][] = [];
    for (const [group, items] of visibleGroups) {
      if (remaining <= 0) break;
      if (items.length <= remaining) {
        out.push([group, items]);
        remaining -= items.length;
      } else {
        out.push([group, items.slice(0, remaining)]);
        remaining = 0;
      }
    }
    return out;
  }, [paginateAllViews, visibleGroups, allViewsLimit]);
  const remainingAllViews = paginateAllViews ? Math.max(0, filteredAllItems.length - displayedAllItems.length) : 0;
  const filteredMeasureGroups = useMemo(() => {
    const q = measureQuery.trim().toLowerCase();
    if (!q) return measureGroups;
    return measureGroups
      .map(([g, items]) => [g, items.filter((it) => `${it.title} ${g}`.toLowerCase().includes(q))] as [string, InsightInfo[]])
      .filter(([, items]) => items.length > 0);
  }, [measureGroups, measureQuery]);

  const jumpToTile = (id: string) => {
    setActiveTab("dashboard");
    const targetItem = visibleItems.find((it) => it.id === id);
    if (supportsCuratedCanvas && targetItem) {
      if (!canvasIdSet.has(id)) {
        handleToggleCanvasItem(targetItem);
      }
      setActiveCategory("Canvas");
    } else if (targetItem) {
      setActiveCategory(categoryOf(groupKey(targetItem)));
    }
    setTimeout(() => {
      document.getElementById(`insight-${id}`)?.scrollIntoView?.({ behavior: "smooth", block: "start" });
    }, 30);
  };

  const focusedRef = useRef<string | null>(null);
  useEffect(() => {
    if (!initialFocusId || focusedRef.current === initialFocusId) return;
    if (!visibleItems.some((it) => it.id === initialFocusId)) return;
    focusedRef.current = initialFocusId;
    jumpToTile(initialFocusId);
  }); // eslint-disable-line react-hooks/exhaustive-deps

  const bentoCustom = isBentoCustomized(bento);

  return (
    <AdvancedCtx.Provider value={advanced}>
    <MeasureChecksContext.Provider value={measureChecks}>
    <div ref={gridContainerRef} className="mx-auto w-full max-w-[1680px] space-y-4 text-[14px] leading-6">
      {/* Single Unified h-12 Studio Header: Liquid Glass 4-Mode Switcher + Effortless Actions */}
      <div
        className="flex min-h-12 flex-wrap items-center justify-between gap-3 border-b border-border/80 pb-2"
        data-testid="insights-view-tabs"
      >
        <div
          ref={tabsGlass}
          role="tablist"
          aria-label="Analytics studio views"
          className="liquid-glass-pill inline-flex items-center gap-0.5 overflow-x-auto rounded-lg p-0.5"
        >
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "dashboard" && effectiveCategory === "Canvas"}
            onClick={() => {
              setActiveTab("dashboard");
              setActiveCategory("Canvas");
            }}
            data-testid="tab-dashboard"
            className={cn(
              "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-3 text-[12.5px] font-medium transition-colors cursor-pointer",
              activeTab === "dashboard" && effectiveCategory === "Canvas"
                ? "liquid-glass-active"
                : "text-muted hover:text-fg",
            )}
          >
            <LayoutGrid className="size-3.5 shrink-0" strokeWidth={1.9} aria-hidden />
            My charts
            <span className="num text-[11px] opacity-75">
              {canvasItems.length}
            </span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "dashboard" && effectiveCategory !== "Canvas"}
            onClick={() => {
              setActiveTab("dashboard");
              setActiveCategory("All");
            }}
            data-testid="tab-all-views"
            className={cn(
              "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-3 text-[12.5px] font-medium transition-colors cursor-pointer",
              activeTab === "dashboard" && effectiveCategory !== "Canvas"
                ? "liquid-glass-active"
                : "text-muted hover:text-fg",
            )}
          >
            <Layers className="size-3.5 shrink-0" strokeWidth={1.9} aria-hidden />
            All charts
            <span className="num text-[11px] opacity-75">{visibleItems.length}</span>
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={activeTab === "agent"}
            onClick={() => {
              handleGenieModeChange("agent");
              setActiveTab("agent");
            }}
            {...(activeTab !== "agent"
              ? hoverPrefetchProps("insights-tab:agent", () => {
                  void loadInsightsAsk();
                })
              : {})}
            data-testid="tab-genie-agent"
            className={cn(
              "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-3 text-[12.5px] font-medium transition-colors cursor-pointer",
              activeTab === "agent" ? "liquid-glass-active" : "text-muted hover:text-fg",
            )}
          >
            <Sparkles className="size-3.5 shrink-0" strokeWidth={1.9} aria-hidden />
            Agent
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={ADVANCED_TABS.includes(activeTab)}
            onClick={() => setActiveTab(ADVANCED_TABS.includes(activeTab) ? activeTab : advanced ? "benchmarks" : "monitors")}
            {...(!ADVANCED_TABS.includes(activeTab)
              ? hoverPrefetchProps("insights-tab:benchmarks", () => {
                  void loadBenchmarksPanel();
                })
              : {})}
            data-testid="tab-advanced"
            className={cn(
              "inline-flex h-7 shrink-0 items-center gap-1.5 rounded-md px-3 text-[12.5px] font-medium transition-colors cursor-pointer",
              ADVANCED_TABS.includes(activeTab) ? "liquid-glass-active" : "text-muted hover:text-fg",
            )}
          >
            <Network className="size-3.5 shrink-0" strokeWidth={1.9} aria-hidden />
            Advanced
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-1">
          {activeTab === "dashboard" && list.scope === "self" && (
            <p className="mr-2 text-[12px] text-muted">The team views show your own row only.</p>
          )}
          {visibleItems.length > 0 && (
            <button
              type="button"
              onClick={() => setLibraryOpen(true)}
              {...hoverPrefetchProps("insights-chunk:library", () => {
                void loadWidgetLibraryDrawer();
              })}
              data-testid="open-widget-library"
              className="inline-flex h-7 items-center gap-1.5 rounded-md border border-transparent px-2.5 text-[12px] font-medium text-muted transition-colors hover:border-border hover:bg-hover hover:text-fg cursor-pointer"
            >
              <Plus className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              Add a chart
            </button>
          )}
          {activeTab !== "monitors" && <button
            type="button"
            onClick={() => setCreateTriggerOpen(true)}
            {...hoverPrefetchProps("insights-chunk:trigger", () => {
              void loadCreateTriggerModal();
            })}
            data-testid="new-trigger-btn"
            className="inline-flex h-7 items-center gap-1.5 rounded-md border border-transparent px-2.5 text-[12px] font-medium text-muted transition-colors hover:border-border hover:bg-hover hover:text-fg cursor-pointer"
          >
            <Bell className="size-3.5 shrink-0" strokeWidth={1.9} aria-hidden />
            Set alert
          </button>}
          <button
            type="button"
            onClick={() => setCreateInsightOpen(true)}
            {...hoverPrefetchProps("insights-chunk:create", () => {
              void loadCreateInsightModal();
            })}
            data-testid="new-chart-link"
            className="ml-1 inline-flex h-7 items-center gap-1.5 rounded-md bg-fg px-3 text-[12px] font-medium text-bg transition-opacity hover:opacity-90 cursor-pointer"
          >
            New chart
          </button>
        </div>
      </div>

      {ADVANCED_TABS.includes(activeTab) && (
        <div role="tablist" aria-label="Advanced" className="flex flex-wrap items-center gap-1" data-testid="advanced-tabs">
          {ADVANCED_TAB_LABELS.filter(([k]) => advanced || !BUILDER_ONLY_TABS.includes(k)).map(([k, label]) => (
            <button
              key={k}
              type="button"
              role="tab"
              aria-selected={activeTab === k}
              onClick={() => setActiveTab(k)}
              data-testid={`tab-${k}`}
              className={cn(
                "inline-flex h-7 shrink-0 items-center rounded-md px-2.5 text-[12.5px] font-medium transition-colors cursor-pointer",
                activeTab === k ? "bg-surface-2 text-fg" : "text-muted hover:bg-hover hover:text-fg",
              )}
            >
              {label}
            </button>
          ))}
        </div>
      )}

      <p className="max-w-[90ch] text-[13px] leading-5 text-muted" data-testid="insights-tab-help">
        {tabHelp(activeTab, effectiveCategory === "Canvas")}
      </p>

      {(activeTab === "dashboard" || activeTab === "agent") && (
        <GenieOneBar
          mode={genieMode}
          onModeChange={handleGenieModeChange}
          onSubmitPrompt={handleGeniePrompt}
          onToggleDecisionBot={() => setDecisionBotOpen((v) => !v)}
          onOpenGuide={() => setGenieSpaceOpen(true)}
          decisionBotOpen={decisionBotOpen}
          measures={list.measures ?? []}
          sessionInstruction={sessionInstruction}
          roles={authState.status === "signed-in" && !viewing ? authState.me.roles : undefined}
          owner={authState.status === "signed-in" && !viewing ? authState.me.owner : undefined}
        />
      )}

      {/* Decision Bot (Neon): talk or type a decision; it asks the same Ask and starts the same
          Assist jobs and drafts. Every reader (owner 12-02: no feature hidden for the pilot). */}
      {decisionBotOpen && activeTab === "dashboard" && (
        <div
          className="rounded-xl border border-border-strong/70 bg-surface/65 p-4"
          data-testid="insights-decision-bot-drawer"
        >
          <SafeBoundary label="Decision Bot">
            <DecisionBotPanel
              pathname="/insights"
              pageContext={`Insights canvas (${canvasItems.map((i) => i.title).slice(0, 5).join(", ")})`}
            />
          </SafeBoundary>
        </div>
      )}

      {askOpen && activeTab === "dashboard" && (
        <div className="rounded-xl border border-border/80 bg-surface/60 p-4" data-testid="insights-ask-panel">
          <SafeBoundary label="Ask about your numbers">
            <InsightsAsk
              mode={genieMode}
              customInstruction={sessionInstruction}
              onPinned={onChanged}
              queuedPrompt={queuedAskPrompt}
              onConsumedPrompt={() => setQueuedAskPrompt(null)}
              measures={list.measures ?? []}
              advanced={advanced}
            />
          </SafeBoundary>
        </div>
      )}

      {activeTab === "agent" ? (
        <div className="rounded-xl border border-border/80 bg-surface/60 p-4 space-y-4" data-testid="genie-agent-workspace">
          <SafeBoundary label="Genie Agent Mode">
            <InsightsAsk
              mode="agent"
              customInstruction={sessionInstruction}
              measures={list.measures ?? []}
              advanced={advanced}
              onPinned={onChanged}
              queuedPrompt={queuedAskPrompt}
              onConsumedPrompt={() => setQueuedAskPrompt(null)}
            />
          </SafeBoundary>
        </div>
      ) : activeTab === "benchmarks" ? (
        <div data-testid="benchmarks-workspace">
          <BenchmarksPanel
            list={list}
            monitorLine={monitorLine}
            onJumpToTile={jumpToTile}
            initialSubTab="checks"
          />
        </div>
      ) : activeTab === "ontology" ? (
        <OntologyAndMeasuresPanel
          measures={list.measures ?? []}
          items={visibleItems}
          canvasIdSet={canvasIdSet}
          onToggleCanvas={handleToggleCanvasItem}
          onJumpToTile={jumpToTile}
          onChanged={onChanged}
        />
      ) : activeTab === "monitors" ? (
        <div className="space-y-8" data-testid="monitors-quality-panel">
          <SafeBoundary label="Scheduled findings">
            <InsightNewsList />
          </SafeBoundary>
          <BenchmarksPanel
            list={list}
            monitorLine={monitorLine}
            onJumpToTile={jumpToTile}
          />
          <div className="border-t border-border pt-6">
            <SafeBoundary label="Saved briefs">
              <MonitorsAndBriefsPanel
                list={list}
                monitorLine={monitorLine}
                onJumpToTile={jumpToTile}
              />
            </SafeBoundary>
          </div>
        </div>
      ) : (
        <>
          {(list.saving || editing || bentoCustom || list.layout_problem) && (
            <Customise
              list={list}
              hiddenItems={combinedHiddenItems}
              editing={editing}
              bentoCustom={bentoCustom}
              onToggle={toggleEditing}
              onAddBack={handleAddBack}
              onReset={handleReset}
              inHeader={onEditingChange !== undefined}
            />
          )}

          {list.saving && effectiveCategory !== "Canvas" && <Monitors items={visibleItems} />}

          {/* Domain Filter Strip (shown only in All views, never duplicating My canvas) */}
          {effectiveCategory !== "Canvas" && (allGroups.length > 2 || supportsCuratedCanvas) && (
            <nav
              aria-label="Groups"
              className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-x-3 gap-y-2 border-b border-border bg-canvas/95 py-2"
              data-testid="insight-groups"
            >
              <div role="tablist" aria-label="Categories" className="flex min-w-0 flex-1 flex-wrap items-center gap-1.5">
                <button
                  type="button"
                  role="tab"
                  aria-selected={effectiveCategory === "All"}
                  onClick={() => setActiveCategory("All")}
                  className={cn(
                    "inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md px-3 text-[13px] font-medium whitespace-nowrap transition-colors cursor-pointer",
                    effectiveCategory === "All" ? "bg-surface-2 text-fg" : "text-muted hover:bg-hover hover:text-fg",
                  )}
                >
                  All
                  <span className="num text-[11px] text-faint">{visibleItems.length}</span>
                </button>
                {categories.map(({ cat, charts, measures, total }) => (
                  <button
                    key={cat}
                    type="button"
                    role="tab"
                    aria-selected={effectiveCategory === cat}
                    title={charts > 0 && measures > 0 ? `${cat}: ${charts} ${charts === 1 ? "chart" : "charts"}, ${measures} ${measures === 1 ? "measure" : "measures"}` : undefined}
                    onClick={() => setActiveCategory(cat)}
                    className={cn(
                      "inline-flex h-8 shrink-0 items-center gap-1.5 rounded-md px-3 text-[13px] font-medium whitespace-nowrap transition-colors duration-150 ease-[cubic-bezier(0.2,0,0,1)] cursor-pointer",
                      effectiveCategory === cat ? "bg-surface-2 text-fg" : "text-muted hover:bg-hover hover:text-fg",
                    )}
                  >
                    {cat}
                    <span className="num text-[11px] text-faint">{total}</span>
                  </button>
                ))}
              </div>
              <div className="ml-auto flex shrink-0 items-center gap-2">
                {supportsCuratedCanvas && (
                  <label className="relative flex h-7 items-center rounded-md border border-border bg-bg px-2 text-[12px] focus-within:border-border-strong">
                    <Search className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                    <input
                      type="text"
                      value={allViewsQuery}
                      onChange={(e) => setAllViewsQuery(e.target.value)}
                      placeholder="Filter views"
                      aria-label="Filter views"
                      data-testid="all-views-search"
                      className="ml-1.5 w-32 bg-transparent text-fg outline-none focus-visible:outline-none placeholder:text-faint sm:w-40"
                    />
                    {allViewsQuery && (
                      <button
                        type="button"
                        onClick={() => setAllViewsQuery("")}
                        aria-label="Clear view filter"
                        data-testid="all-views-search-clear"
                        className="ml-1 inline-flex size-4 shrink-0 items-center justify-center rounded text-faint hover:text-fg cursor-pointer"
                      >
                        <X className="size-3" strokeWidth={2} aria-hidden />
                      </button>
                    )}
                  </label>
                )}
                {totalMeasures > 0 && (
                  <div ref={measuresRef} className="relative shrink-0">
                  <button
                    type="button"
                    aria-expanded={measuresOpen}
                    onClick={() => setMeasuresOpen((v) => !v)}
                    data-testid="browse-measures"
                    className={cn(
                      "inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-bg px-2.5 text-[12.5px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover cursor-pointer",
                      measuresOpen && "border-accent bg-accent-soft",
                    )}
                  >
                    <span>Browse measures ({totalMeasures})</span>
                    <ChevronDown className={cn("size-3.5 text-muted transition-transform", measuresOpen && "rotate-180")} strokeWidth={2} aria-hidden />
                  </button>
                  {measuresOpen && (
                    <div
                      style={{ backgroundColor: "var(--bg, #ffffff)" }}
                      className="absolute right-0 z-30 mt-1.5 w-[340px] max-w-[calc(100vw-2rem)] rounded-lg border border-border-strong bg-bg p-3 shadow-xl"
                      data-testid="measures-drawer"
                    >
                      <label className="flex h-8 items-center gap-2 rounded-lg border border-border bg-bg/90 px-2.5 text-[12.5px] focus-within:border-accent">
                        <Search className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                        <input
                          type="search"
                          value={measureQuery}
                          onChange={(e) => setMeasureQuery(e.target.value)}
                          placeholder="Filter measures"
                          aria-label="Filter measures"
                          className="min-w-0 flex-1 bg-transparent text-fg outline-none focus-visible:outline-none placeholder:text-faint"
                        />
                      </label>
                      <div className="mt-2.5 max-h-80 space-y-3 overflow-y-auto pr-1">
                        {filteredMeasureGroups.length === 0 ? (
                          <p className="px-1 py-2 text-[12px] text-muted">No measure matches that.</p>
                        ) : (
                          filteredMeasureGroups.map(([group, items]) => {
                            const cat = categoryOf(group);
                            return (
                              <div key={group} className="space-y-1">
                                <button
                                  type="button"
                                  onClick={() => {
                                    setActiveCategory(cat);
                                    setMeasuresOpen(false);
                                  }}
                                  className="flex w-full items-center justify-between px-1.5 text-[11px] font-semibold uppercase tracking-[0.04em] text-faint hover:text-fg cursor-pointer"
                                >
                                  <span>{cat}</span>
                                  <span className="num">{items.length}</span>
                                </button>
                                <ul className="space-y-0.5">
                                  {items.map((it) => (
                                    <li key={it.id}>
                                      <button
                                        type="button"
                                        onClick={() => {
                                          setMeasuresOpen(false);
                                          jumpToTile(it.id);
                                        }}
                                        className="block w-full truncate rounded-md px-2 py-1 text-left text-[12.5px] text-fg hover:bg-hover cursor-pointer"
                                      >
                                        {it.title}
                                      </button>
                                    </li>
                                  ))}
                                </ul>
                              </div>
                            );
                          })
                        )}
                      </div>
                    </div>
                  )}
                </div>
              )}
              </div>
            </nav>
          )}

          {effectiveCategory !== "All" && effectiveCategory !== "Canvas" && visibleGroups.length > 1 && (() => {
            const activeMeta = categories.find((c) => c.cat === effectiveCategory);
            const measureGroup = visibleGroups.find(([g]) => /^Measures:\s*/i.test(g));
            if (!activeMeta || activeMeta.charts === 0 || activeMeta.measures === 0) return null;
            const measureAnchor = measureGroup ? `#insight-group-${measureGroup[0].toLowerCase().replace(/[^a-z0-9]+/g, "-")}` : null;
            return (
              <div className="flex flex-wrap items-center justify-between gap-2 text-[12.5px] text-muted" data-testid="category-breakdown">
                <span className="inline-flex flex-wrap items-center gap-2.5 tabular-nums">
                  <span className="font-medium text-fg">{effectiveCategory}</span>
                  <span className="h-3 w-px bg-border" aria-hidden />
                  <span>{activeMeta.charts} {activeMeta.charts === 1 ? "chart" : "charts"}</span>
                  <span className="h-3 w-px bg-border" aria-hidden />
                  <span>{activeMeta.measures} {activeMeta.measures === 1 ? "measure" : "measures"}</span>
                </span>
                {measureAnchor && (
                  <a href={measureAnchor} className="text-[12px] font-medium text-accent hover:underline">
                    Jump to measures ({activeMeta.measures})
                  </a>
                )}
              </div>
            );
          })()}

          {/* Unified Curated Executive Canvas OR 12-Column Responsive Bento Grid per Domain */}
          {effectiveCategory === "Canvas" ? (
            <section className="space-y-3" aria-label="Canvas" data-testid="curated-canvas">
              <CanvasMicroRow
                shown={canvasItems.length}
                spare={visibleItems.length - canvasItems.length}
                onLibrary={() => setLibraryOpen(true)}
                onClear={canvasItems.length > 0 ? handleClearCanvas : undefined}
              />
              {clearedCanvas && (
                <div role="status" className="flex items-center justify-between gap-2 rounded-xl border border-border bg-surface/70 px-3 py-2 text-[13px]" data-testid="canvas-cleared">
                  <span>My charts is empty.</span>
                  <button type="button" className="font-semibold text-accent hover:underline" onClick={undoClearCanvas} data-testid="undo-clear-canvas">Undo</button>
                </div>
              )}
              {canvasItems.length === 0 ? (
                <div className="rounded-2xl border border-border/80 bg-surface/60 p-8 text-center space-y-4" data-testid="empty-canvas-builder">
                  <div className="space-y-1">
                    <p className="text-[15px] font-semibold text-fg">No charts here yet</p>
                    <p className="text-[13px] text-muted">Pick charts from the full list, ask for a new one, or start from a set for your area.</p>
                  </div>
                  <div className="flex flex-wrap items-center justify-center gap-2">
                    <button
                      type="button"
                      onClick={() => setLibraryOpen(true)}
                      className="inline-flex h-8 items-center gap-1.5 rounded-md bg-fg px-3.5 text-[12.5px] font-medium text-bg hover:opacity-90 cursor-pointer"
                    >
                      <Plus className="size-3.5" aria-hidden />
                      Choose charts
                    </button>
                    <button
                      type="button"
                      onClick={() => setCreateInsightOpen(true)}
                      className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border bg-bg px-3 text-[12.5px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                    >
                      <Sparkles className="size-3.5" aria-hidden />
                      New chart
                    </button>
                  </div>
                  <div className="flex flex-wrap items-center justify-center gap-1.5 pt-1">
                    <span className="text-[11.5px] text-muted mr-1">Start with:</span>
                    {STARTER_CANVAS_PRESETS.map((preset) => (
                      <button
                        key={preset.key}
                        type="button"
                        onClick={() => handleApplyPreset(preset.ids)}
                        data-testid={`canvas-preset-${preset.key}`}
                        className="inline-flex h-7 items-center rounded-md border border-border bg-bg px-2.5 text-[12px] text-muted transition-colors hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
                      >
                        {preset.label}
                      </button>
                    ))}
                  </div>
                </div>
              ) : (
                <div className="grid grid-cols-1 items-start gap-4 [overflow-anchor:none] lg:grid-cols-12 lg:grid-flow-dense" data-testid="bento-grid">
                  {canvasItems.map((it) => {
                    const pool = canvasItems.map((x) => x.id);
                    return (
                      <SafeBoundary
                        key={it.id}
                        label={it.title || "Insight tile"}
                        resetKey={it.id}
                        className="col-span-full flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-surface/70 px-4 py-3 text-[13px] text-muted"
                      >
                        <InsightTile
                          item={it}
                          onRemoved={onChanged}
                          entry={feed?.[it.id]}
                          streaming={feed ? !!streaming : undefined}
                          arrange={arrangeOf(it, pool)}
                          quickDrag={quickDragOf(it, pool)}
                          sizeOverride={bento.sizes[it.id] ?? canvasBalancedSizes[it.id]}
                          heightOverride={bento.heights?.[it.id]}
                          chartKindOverride={bento.chartKinds?.[it.id]}
                          onResize={(sz) => handleResize(it.id, sz)}
                          onHeightResize={(h) => handleHeightResize(it.id, h)}
                          onChartKind={(k) => handleChartKind(it.id, k)}
                          onSetTrigger={() => openTriggerFor(it.measure?.name || it.title)}
                          onRemoveFromCanvas={() => handleRemoveFromCanvas(it.id)}
                          fillSolo={canvasItems.length === 1}
                          measureDimensions={it.measure?.id ? dimensionsByMeasure.get(it.measure.id) : undefined}
                          forceInspectOpen={inspectTileId === it.id}
                        />
                      </SafeBoundary>
                    );
                  })}
                </div>
              )}
            </section>
          ) : filteredAllItems.length === 0 ? (
            <div className="border-y border-border py-8 text-center text-[13px] text-muted" data-testid="all-views-empty">
              <p>No views match &ldquo;{allViewsQuery.trim()}&rdquo;.</p>
              <button
                type="button"
                onClick={() => setAllViewsQuery("")}
                className="mt-2 font-medium text-accent hover:underline cursor-pointer"
              >
                Clear filter
              </button>
            </div>
          ) : effectiveCategory === "All" && displayedGroups.length >= 2 && displayedGroups.some(([, items]) => items.length === 1) ? (
            <section className="space-y-3" aria-label="All dashboard widgets" data-testid="unified-bento-canvas">
              <div className="grid grid-cols-1 items-start gap-4 [overflow-anchor:none] lg:grid-cols-12 lg:grid-flow-dense" data-testid="bento-grid">
                {displayedAllItems.map((it) => {
                  const pool = displayedAllItems.map((x) => x.id);
                  return (
                    <SafeBoundary
                      key={it.id}
                      label={it.title || "Insight tile"}
                      resetKey={it.id}
                      className="col-span-full flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-surface/70 px-4 py-3 text-[13px] text-muted"
                    >
                      <InsightTile
                        item={it}
                        onRemoved={onChanged}
                        entry={feed?.[it.id]}
                        streaming={feed ? !!streaming : undefined}
                        arrange={arrangeOf(it, pool)}
                        quickDrag={quickDragOf(it, pool)}
                        sizeOverride={bento.sizes[it.id]}
                        heightOverride={bento.heights?.[it.id]}
                        chartKindOverride={bento.chartKinds?.[it.id]}
                        onResize={(sz) => handleResize(it.id, sz)}
                        onHeightResize={(h) => handleHeightResize(it.id, h)}
                        onChartKind={(k) => handleChartKind(it.id, k)}
                        onSetTrigger={() => openTriggerFor(it.measure?.name || it.title)}
                        fillSolo={displayedAllItems.length === 1}
                        measureDimensions={it.measure?.id ? dimensionsByMeasure.get(it.measure.id) : undefined}
                        forceInspectOpen={inspectTileId === it.id}
                      />
                    </SafeBoundary>
                  );
                })}
              </div>
              {remainingAllViews > 0 && (
                <div className="flex items-center justify-center pt-2">
                  <button
                    type="button"
                    data-testid="all-views-show-more"
                    onClick={() => setAllViewsLimit((n) => n + ALL_VIEWS_PAGE_SIZE)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border-strong bg-surface px-3.5 text-[12.5px] font-medium text-fg transition-colors hover:bg-surface-2 cursor-pointer"
                  >
                    Show more views ({remainingAllViews} remaining)
                  </button>
                </div>
              )}
            </section>
          ) : (
            <>
              {displayedGroups.map(([group, items]) => {
                const isMeasureGroup = /^Measures:\s*/i.test(group);
                const cat = categoryOf(group);
                const catMeta = categories.find((c) => c.cat === cat);
                const hasBoth = Boolean(catMeta && catMeta.charts > 0 && catMeta.measures > 0);
                const unfilteredGroupTotal = isMeasureGroup ? (catMeta?.measures ?? items.length) : (catMeta?.charts ?? items.length);
                const matchedGroupTotal =
                  visibleGroups.find(([g]) => g === group)?.[1].length ?? items.length;
                const fullGroupTotal = allViewsNeedle ? matchedGroupTotal : unfilteredGroupTotal;
                const unitLabel = isMeasureGroup ? (fullGroupTotal === 1 ? "measure" : "measures") : (fullGroupTotal === 1 ? "chart" : "charts");
                const headingText =
                  effectiveCategory !== "All" && effectiveCategory !== "Canvas" && hasBoth
                    ? isMeasureGroup
                      ? "Governed measures"
                      : "Charts"
                    : group;
                const groupPool = items.map((x) => x.id);
                return (
                  <section
                    key={group}
                    id={`insight-group-${group.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`}
                    className="scroll-mt-16 space-y-3"
                    aria-label={group}
                  >
                    <h2 className="flex items-baseline gap-2 border-b border-border/80 pb-2 text-[14.5px] font-semibold tracking-[-0.02em] text-fg">
                      <span>{headingText}</span>
                      <span className="num text-[12px] font-normal text-muted">
                        {hasBoth ? `${fullGroupTotal} ${unitLabel}` : fullGroupTotal}
                      </span>
                    </h2>
                    <div className="grid grid-cols-1 items-start gap-4 [overflow-anchor:none] lg:grid-cols-12 lg:grid-flow-dense" data-testid="bento-grid">
                      {items.map((it) => (
                        <SafeBoundary
                          key={it.id}
                          label={it.title || "Insight tile"}
                          resetKey={it.id}
                          className="col-span-full flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border bg-surface/70 px-4 py-3 text-[13px] text-muted"
                        >
                          <InsightTile
                            item={it}
                            onRemoved={onChanged}
                            entry={feed?.[it.id]}
                            streaming={feed ? !!streaming : undefined}
                            arrange={arrangeOf(it, groupPool)}
                            quickDrag={quickDragOf(it, groupPool)}
                            sizeOverride={bento.sizes[it.id]}
                            heightOverride={bento.heights?.[it.id]}
                            chartKindOverride={bento.chartKinds?.[it.id]}
                            onResize={(sz) => handleResize(it.id, sz)}
                            onHeightResize={(h) => handleHeightResize(it.id, h)}
                            onChartKind={(k) => handleChartKind(it.id, k)}
                            onSetTrigger={() => openTriggerFor(it.measure?.name || it.title)}
                            fillSolo={items.length === 1}
                            measureDimensions={it.measure?.id ? dimensionsByMeasure.get(it.measure.id) : undefined}
                            forceInspectOpen={inspectTileId === it.id}
                          />
                        </SafeBoundary>
                      ))}
                    </div>
                  </section>
                );
              })}
              {remainingAllViews > 0 && (
                <div className="flex items-center justify-center pt-2">
                  <button
                    type="button"
                    data-testid="all-views-show-more"
                    onClick={() => setAllViewsLimit((n) => n + ALL_VIEWS_PAGE_SIZE)}
                    className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border-strong bg-surface px-3.5 text-[12.5px] font-medium text-fg transition-colors hover:bg-surface-2 cursor-pointer"
                  >
                    Show more views ({remainingAllViews} remaining)
                  </button>
                </div>
              )}
            </>
          )}

          {list.saving && !visibleItems.some((i) => i.saved) && (
            <p className="text-[13px] text-muted">Ask for a chart above and keep it from the answer: it shows here and is read fresh each time.</p>
          )}
        </>
      )}

      {/* Floating pointer drag indicator (zero browser screenshot ghost) */}
      {pointerDrag && (() => {
        const chip = (
          <div
            data-dir="w"
            data-testid="drag-floating-chip"
            style={{ left: pointerDrag.x + 14, top: pointerDrag.y + 14 }}
            className="liquid-glass-dock pointer-events-none fixed z-50 flex items-center gap-2 rounded-lg px-3 py-1.5 text-[12px] font-medium text-fg"
          >
            <GripVertical className="size-3.5 text-accent-text" strokeWidth={2} aria-hidden />
            <span className="max-w-[240px] truncate">{pointerDrag.title}</span>
          </div>
        );
        return typeof document !== "undefined" ? createPortal(chip, document.body) : chip;
      })()}

      {libraryOpen && (
        <WidgetLibraryDrawer
          open={libraryOpen}
          onClose={() => setLibraryOpen(false)}
          allItems={visibleItems}
          canvasIdSet={canvasIdSet}
          onToggleCanvas={handleToggleCanvasItem}
          onResetCurated={handleResetCurated}
        />
      )}

      {genieSpaceOpen && (
        <GenieKnowledgeDrawer
          open={genieSpaceOpen}
          onClose={() => setGenieSpaceOpen(false)}
          list={list}
          canvasItems={canvasItems}
          onRunQuestion={runSampleQuestion}
          onJumpToTile={jumpToTile}
          onInspectTile={(id) => {
            setInspectTileId(id);
            jumpToTile(id);
          }}
          advanced={advanced}
          onOpenOntology={() => setActiveTab("ontology")}
          onOpenBenchmarks={() => setActiveTab("benchmarks")}
          sessionInstruction={sessionInstruction}
          onSessionInstructionChange={setSessionInstruction}
        />
      )}

      {createInsightOpen && (
        <CreateInsightModal
          open={createInsightOpen}
          onClose={() => {
            setCreateInsightOpen(false);
            setPortedTile(null);
          }}
          items={visibleItems}
          measures={list.measures}
          canvasIdSet={canvasIdSet}
          initialMode="custom"
          initialTitle={portedTile?.title ?? ""}
          initialPrompt={portedTile?.question || portedTile?.summary || ""}
          initialSql={portedTile?.sql ?? ""}
          allowPinToHome
          onOpenTrigger={(seed) => {
            setCreateInsightOpen(false);
            setTriggerMeasureName(seed || undefined);
            setCreateTriggerOpen(true);
          }}
          onAddTile={(tileId: string, layout?: CreateInsightLayout) => {
            const matched = visibleItems.find((it) => it.id === tileId);
            if (matched && !canvasIdSet.has(tileId)) {
              handleToggleCanvasItem(matched);
            }
            if (layout?.size) {
              handleResize(tileId, layout.size);
            }
            if (layout?.chartKind) {
              handleChartKind(tileId, layout.chartKind);
            }
            setActiveTab("dashboard");
            if (supportsCuratedCanvas) setActiveCategory("Canvas");
          }}
          onCreated={(created, layout) => {
            setOptimisticItems((prev) => (prev.some((x) => x.id === created.id) ? prev : [...prev, created]));
            const nextPool = visibleItems.some((x) => x.id === created.id)
              ? visibleItems
              : [...visibleItems, created];
            updateBento((prev) => {
              const baseCanvas = prev.canvasIds !== undefined
                ? prev.canvasIds
                : roleCanvasIds(roles, nextPool, DEFAULT_CANVAS_TILES);
              const nextCanvas = baseCanvas.includes(created.id) ? baseCanvas : [...baseCanvas, created.id];
              return {
                ...prev,
                hidden: prev.hidden.filter((x) => x !== created.id),
                canvasIds: nextCanvas,
                sizes: layout?.size ? { ...prev.sizes, [created.id]: layout.size } : prev.sizes,
                chartKinds: layout?.chartKind
                  ? { ...(prev.chartKinds ?? {}), [created.id]: layout.chartKind }
                  : prev.chartKinds,
              };
            });
            onChanged();
            setActiveTab("dashboard");
            const nextDistinctGroups = new Set(nextPool.map((it) => groupKey(it)));
            if (supportsCuratedCanvas || (nextPool.length > 8 && nextDistinctGroups.size > 1)) {
              setActiveCategory("Canvas");
            }
          }}
        />
      )}

      {createTriggerOpen && (
        <CreateTriggerModal
          open={createTriggerOpen}
          onClose={() => {
            setCreateTriggerOpen(false);
            setTriggerMeasureName(undefined);
          }}
          measures={list.measures}
          initialMeasureName={triggerMeasureName}
          onCreated={() => {
            onChanged();
            setActiveTab("monitors");
          }}
        />
      )}
    </div>
    </MeasureChecksContext.Provider>
    </AdvancedCtx.Provider>
  );
}

/** The canvas's top row, as on a product-analytics dashboard: how many tiles, when they were last
 *  read (the newest read any tile reports), and Refresh all, Add from library and Lineage on the
 *  right, quiet until pointed at. */
function CanvasMicroRow({ shown, spare, onLibrary, onClear }: { shown: number; spare: number; onLibrary: () => void; onClear?: () => void }) {
  const [latest, setLatest] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [, tick] = useState(0);
  useEffect(() => {
    const seen = (e: Event) => {
      const t = (e as CustomEvent<string>).detail;
      if (typeof t === "string") { setLatest((cur) => (!cur || t > cur ? t : cur)); setBusy(false); }
    };
    window.addEventListener("workbench:insight-read", seen);
    const clock = window.setInterval(() => tick((n) => n + 1), 30_000);
    return () => { window.removeEventListener("workbench:insight-read", seen); window.clearInterval(clock); };
  }, []);
  return (
    <div className="canvas-micro flex flex-wrap items-center justify-between gap-2 text-[12px] text-muted" data-testid="canvas-micro-row">
      <span className="tabular-nums" title="Drag a tile's handle to reorder it, or its bottom-right corner to resize it">{shown} {shown === 1 ? "chart" : "charts"} in My charts{spare > 0 ? ` · ${shown + spare} in All charts` : ""}</span>
      <span className="flex flex-wrap items-center gap-1">
        {latest && <span className="px-1.5 tabular-nums" title={formatDate(latest)}>Read {ago(latest)}</span>}
        {onClear && (
          <button type="button" className="micro-act" data-testid="clear-canvas-btn" onClick={onClear}>
            <X className="size-3" strokeWidth={2} aria-hidden />
            Clear
          </button>
        )}
        <button type="button" className="micro-act" disabled={busy} onClick={() => { setBusy(true); window.dispatchEvent(new Event("workbench:insights-refresh")); window.setTimeout(() => setBusy(false), 20_000); }}>
          <RotateCw className={cn("size-3", busy && "animate-spin")} strokeWidth={2} aria-hidden />
          {busy ? "Refreshing" : "Refresh all"}
        </button>
      </span>
    </div>
  );
}
