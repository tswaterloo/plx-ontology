"use client";

import {
  ArrowUpRight,
  BarChart3,
  Check,
  Code2,
  Copy,
  Database,
  DollarSign,
  Download,
  ExternalLink,
  Filter,
  Flag,
  HelpCircle,
  RotateCw,
  ShieldCheck,
  Table2,
  ThumbsUp,
  Wrench,
} from "@/lib/icons";
import Link from "next/link";
import { useContext, useMemo, useState } from "react";
import {
  buildDrillDownAskHref,
  buildInlineFilterPrompt,
  computeDualCurrencyDisplay,
  CURRENCY_CODE_RE,
  deriveGlassBoxScope,
  deriveTrustTier,
  detectTileCurrency,
  DualCurrencyBadge,
  EmptyChartNotice,
  excludedNotes,
  extractSqlSources,
  INLINE_CURRENCY_OPTIONS,
  INLINE_WINDOW_OPTIONS,
  MeasureChecksContext,
  MONETARY_COL_RE,
  NON_MONEY_SUFFIX_RE,
  recordsHrefFor,
  trustWords,
  checkDay,
  TrustFaceLine,
  type CurrencyBasis,
  type DualCurrencyConversion,
  type GlassBoxScope,
  type InlineCurrencyDisplay,
  type InlineFilterSelection,
  type InlineWindowFilter,
  type TrustTierInfo,
  type TrustTierKind,
} from "@/components/insights/glass-box-helpers";
import { sendNoteFeedback } from "@/lib/api";
import { insightTilePortPayload, portToAsk } from "@/lib/ask-port";
import { cn } from "@/lib/cn";
import { ago, formatDate } from "@/lib/format";
import type { InsightInfo, InsightResult } from "@/lib/types";

export {
  buildDrillDownAskHref,
  buildInlineFilterPrompt,
  computeDualCurrencyDisplay,
  deriveGlassBoxScope,
  deriveTrustTier,
  detectTileCurrency,
  DualCurrencyBadge,
  EmptyChartNotice,
  excludedNotes,
  INLINE_CURRENCY_OPTIONS,
  INLINE_WINDOW_OPTIONS,
  MeasureChecksContext,
  trustWords,
  checkDay,
  TrustFaceLine,
  type CurrencyBasis,
  type DualCurrencyConversion,
  type GlassBoxScope,
  type InlineCurrencyDisplay,
  type InlineFilterSelection,
  type InlineWindowFilter,
  type TrustTierInfo,
  type TrustTierKind,
};

const INTERNAL_COLS = new Set(["row_count", "unread_cells"]);
const PERSON_COL_RE = /^(?:person|who|busiest_person|owner|assignee|rep|buyer|planner)$/i;
const ENTITY_COL_RE = /^(?:customer|supplier|vendor|account|client|company|item|product|sku|batch|lot|po|so|order|invoice|order_number|po_number|so_number|invoice_number)$/i;
const DOC_NUMBER_RE = /\b(?:PO[- ]?\d{4,8}|SO[- ]?\d{5,10}|OR\d{6,12}|IN\d{6,12}|QT\d{6,12}|BC-\d{4,6}[A-Z]?)\b/i;

export interface UnderlyingPreviewRow {
  index: number;
  cells: {
    column: string;
    raw: string;
    display: string;
    isNumeric: boolean;
    href: string | null;
  }[];
  drillLabel: string;
  drillHref: string;
}

export interface BenchmarkSnapshot {
  latestLabel: string;
  latestValue: number;
  priorLabel: string | null;
  priorValue: number | null;
  averageValue: number;
  minValue: number;
  maxValue: number;
  deltaVsPriorPct: number | null;
  deltaVsAvgPct: number | null;
  currency: string | null;
  periodCount: number;
}

export interface ActivePredicateChip {
  id: string;
  kind: "window" | "entity" | "filter" | "currency" | "exclusion";
  label: string;
  value: string;
}


export const GLASS_BOX_FIX_REASONS = [
  "Wrong date range",
  "Wrong currency",
  "Missing filter",
  "Wrong table join",
] as const;

export type GlassBoxFeedbackAction = "accurate" | "fix" | "review";

const GLASS_BOX_BENCHMARKS_KEY = "plx.insights.benchmarks.v2";

function readBenchmarkVerdict(checkId: string): "verified" | "flagged" | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(GLASS_BOX_BENCHMARKS_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as { verdicts?: Record<string, { status?: string }> } | null;
    const status = parsed?.verdicts?.[checkId]?.status;
    return status === "verified" || status === "flagged" ? status : null;
  } catch {
    return null;
  }
}

function writeBenchmarkVerdict(checkId: string, status: "verified" | "flagged"): void {
  if (typeof window === "undefined") return;
  try {
    const raw = window.localStorage.getItem(GLASS_BOX_BENCHMARKS_KEY);
    const parsed = raw ? (JSON.parse(raw) as Record<string, unknown>) : {};
    const next = {
      custom: Array.isArray(parsed?.custom) ? parsed.custom : [],
      runs: parsed?.runs && typeof parsed.runs === "object" ? parsed.runs : {},
      verdicts: {
        ...(parsed?.verdicts && typeof parsed.verdicts === "object" ? (parsed.verdicts as Record<string, unknown>) : {}),
        [checkId]: { status, at: new Date().toISOString() },
      },
    };
    window.localStorage.setItem(GLASS_BOX_BENCHMARKS_KEY, JSON.stringify(next));
  } catch {
    // ignore storage quota errors
  }
}

const CSV_FORMULA_LEAD_RE = /^[=+\-@\t\r]/;
const NUMERIC_CELL_RE = /^-?\d+(?:\.\d+)?$/;

/** Pure: extract a concise readable WHERE summary from raw SQL when work.filters is empty. */
function extractSqlWherePredicates(sql?: string | null): string[] {
  if (!sql) return [];
  const compact = sql.replace(/\s+/g, " ").trim();
  const m = /\bWHERE\s+(.+?)(?:\bGROUP\s+BY\b|\bORDER\s+BY\b|\bLIMIT\b|\bHAVING\b|;|$)/i.exec(compact);
  if (!m?.[1]) return [];
  return m[1]
    .split(/\s+AND\s+/i)
    .map((p) => p.trim())
    .filter((p) => p.length > 0 && p.length <= 96)
    .slice(0, 4);
}

/**
 * Pure: explicitly list every active filter, date window, entity slice, currency basis,
 * and exclusion applied to the tile so users always know why numbers differ from full-year totals.
 */
export function extractActivePredicates(
  item: InsightInfo,
  data?: InsightResult | null,
  opts?: { filtered?: boolean; activeFilters?: readonly string[] },
): ActivePredicateChip[] {
  const scope = deriveGlassBoxScope(item, data);
  const chips: ActivePredicateChip[] = [];
  const seen = new Set<string>();
  const push = (kind: ActivePredicateChip["kind"], label: string, value: string) => {
    const cleanVal = value.trim();
    if (!cleanVal) return;
    const key = `${kind}::${label}::${cleanVal.toLowerCase()}`;
    if (seen.has(key)) return;
    seen.add(key);
    chips.push({ id: `pred-${chips.length}-${kind}`, kind, label, value: cleanVal });
  };

  if (item.fixed_dates) {
    push("window", "Fixed dates", item.fixed_dates);
  } else if (scope.dateWindow) {
    push("window", "Date window", scope.dateWindow);
  }

  if (scope.entityScope) {
    push("entity", "Entity slice", scope.entityScope);
  }

  const explicitFilters = (data?.work?.filters ?? [])
    .map((f) => String(f.text ?? "").trim())
    .filter(Boolean);
  for (const text of explicitFilters) {
    push("filter", "Filter", text);
  }
  if (explicitFilters.length === 0) {
    for (const pred of extractSqlWherePredicates(data?.sql)) {
      push("filter", "SQL filter", pred);
    }
  }
  for (const extra of opts?.activeFilters ?? []) {
    push("filter", "Active filter", extra);
  }
  if (opts?.filtered && explicitFilters.length === 0 && (opts?.activeFilters?.length ?? 0) === 0) {
    push("filter", "Filter", "Ad-hoc tile filter active");
  }

  if (scope.currency.currencies.length > 1) {
    push("currency", "Currency", `${scope.currency.currencies.join(" / ")} (split)`);
  } else if (scope.currency.primary) {
    push(
      "currency",
      "Currency",
      scope.currency.erpBasis ? `${scope.currency.primary} (${scope.currency.erpBasis})` : scope.currency.primary,
    );
  }

  for (const ex of scope.excludedRules) {
    push("exclusion", "Excluded", ex);
  }

  return chips;
}

/** Pure: RFC-4180 CSV cell escaping with spreadsheet formula-injection neutralization. */
export function escapeCsvCell(value: string | number | null | undefined): string {
  if (value === null || value === undefined) return "";
  if (typeof value === "number") return Number.isFinite(value) ? String(value) : "";
  const raw = String(value);
  const safe = CSV_FORMULA_LEAD_RE.test(raw) && !NUMERIC_CELL_RE.test(raw.trim()) ? `'${raw}` : raw;
  return /[",\r\n]/.test(safe) ? `"${safe.replace(/"/g, '""')}"` : safe;
}

/** Pure: extract all non-internal columns and full returned rows for instant client-side export. */
export function extractExportableRecords(
  data?: InsightResult | null,
): { columns: string[]; rows: (string | null)[][] } {
  const rawCols = data?.columns ?? [];
  const rawRows = data?.rows ?? [];
  if (rawCols.length === 0 || rawRows.length === 0) {
    return { columns: [], rows: [] };
  }
  const keptIndices = rawCols
    .map((c, idx) => ({ c, idx }))
    .filter(({ c }) => !INTERNAL_COLS.has(c.trim().toLowerCase()))
    .map(({ idx }) => idx);
  return {
    columns: keptIndices.map((idx) => rawCols[idx]),
    rows: rawRows.map((r) => keptIndices.map((idx) => (r[idx] === undefined ? null : r[idx]))),
  };
}

/** Pure: serialize columns & rows to RFC-4180 CSV (0-ms client-side export). */
export function buildRecordsCsv(
  columns: readonly string[],
  rows: readonly (readonly (string | number | null | undefined)[])[],
): string {
  if (columns.length === 0) return "";
  const lines = [columns.map(escapeCsvCell).join(",")];
  for (const row of rows) {
    lines.push(columns.map((_, i) => escapeCsvCell(row[i])).join(","));
  }
  return `${lines.join("\r\n")}\r\n`;
}

/** Pure: sanitize a tile title into a clean `.csv` download filename. */
export function csvDownloadFileName(title: string): string {
  const base =
    title
      .replace(/[^A-Za-z0-9._-]+/g, "_")
      .replace(/^_+|_+$/g, "")
      .slice(0, 80) || "insights_records";
  return `${base}.csv`;
}

/** Pure: serialize columns & rows to a pipe-escaped GitHub-Flavored Markdown table. */
export function buildRecordsMarkdownTable(
  columns: readonly string[],
  rows: readonly (readonly (string | number | null | undefined)[])[],
  maxRows = 50,
): string {
  if (columns.length === 0) return "";
  const esc = (v: string | number | null | undefined): string => {
    if (v === null || v === undefined) return "";
    return String(v).replace(/\r?\n/g, " ").replace(/\|/g, "\\|").trim();
  };
  const slice = rows.slice(0, maxRows);
  const numericCol = columns.map((_, ci) => {
    const sample = slice.map((r) => String(r[ci] ?? "").trim()).filter(Boolean);
    return sample.length > 0 && sample.every((s) => NUMERIC_CELL_RE.test(s));
  });
  const header = `| ${columns.map((c) => esc(c.replace(/_/g, " "))).join(" | ")} |`;
  const divider = `| ${numericCol.map((isNum) => (isNum ? "---:" : "---")).join(" | ")} |`;
  const body = slice.map((row) => `| ${columns.map((_, ci) => esc(row[ci])).join(" | ")} |`);
  const footer =
    rows.length > maxRows ? `\n\n_Showing first ${maxRows} of ${rows.length} rows._` : "";
  return [header, divider, ...body].join("\n") + footer;
}

function formatCompactMoney(amount: number, currency: string): string {
  const sign = amount < 0 ? "-" : "";
  const abs = Math.abs(amount);
  let body: string;
  if (abs >= 1e9) body = `${(abs / 1e9).toFixed(abs >= 1e10 ? 1 : 2)}B`;
  else if (abs >= 1e6) body = `${(abs / 1e6).toFixed(abs >= 1e7 ? 1 : 2)}M`;
  else if (abs >= 1e4) body = `${(abs / 1e3).toFixed(1)}k`;
  else body = abs.toLocaleString("en-CA", { minimumFractionDigits: abs >= 100 ? 0 : 2, maximumFractionDigits: 2 });
  return `${sign}${body} ${currency}`;
}

function formatPreviewCell(raw: string | null | undefined, col: string, row: readonly (string | null)[], cols: readonly string[]): string {
  if (raw === null || raw === undefined) return "-";
  const trimmed = raw.trim();
  if (!trimmed) return "-";
  const mo = /^(\d{4})-(\d{2})-01$/.exec(trimmed);
  if (mo && /month|period/i.test(col)) {
    const months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    return `${months[Number(mo[2]) - 1]} ${mo[1]}`;
  }
  if (/^-?\d+(?:\.\d+)?$/.test(trimmed)) {
    const n = Number(trimmed);
    if (Number.isFinite(n)) {
      const ccyIdx = cols.indexOf(`${col}_currency`);
      const ccy = ccyIdx >= 0 ? String(row[ccyIdx] ?? "").trim().toUpperCase() : "";
      const isMoney =
        CURRENCY_CODE_RE.test(ccy) ||
        (!NON_MONEY_SUFFIX_RE.test(col) && MONETARY_COL_RE.test(col));
      if (isMoney) {
        const formatted = n.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
        return CURRENCY_CODE_RE.test(ccy) ? `${formatted} ${ccy}` : formatted;
      }
      return n.toLocaleString("en-CA", { maximumFractionDigits: 2 });
    }
  }
  return trimmed;
}

function cellLinkHref(col: string, raw: string, personKey?: string | null): string | null {
  const val = raw.trim();
  if (!val || val === "-") return null;
  if (PERSON_COL_RE.test(col)) {
    return `/team?person=${encodeURIComponent(personKey || val)}`;
  }
  if (DOC_NUMBER_RE.test(val)) {
    return `/ask?find=${encodeURIComponent(val)}`;
  }
  if (ENTITY_COL_RE.test(col) && !/^-?\d+(?:\.\d+)?$/.test(val) && !/^\d{4}-\d{2}/.test(val)) {
    return `/ask?find=${encodeURIComponent(val)}`;
  }
  return null;
}

/** Pure: build clickable underlying record preview rows for the Glass-Box Inspector. */
export function extractUnderlyingPreviewRows(
  item: InsightInfo,
  data?: InsightResult | null,
  limit = 6,
): { columns: string[]; rows: UnderlyingPreviewRow[] } {
  const rawCols = data?.columns ?? [];
  const rawRows = data?.rows ?? [];
  if (rawCols.length === 0 || rawRows.length === 0) {
    return { columns: [], rows: [] };
  }

  const keptIndices = rawCols
    .map((c, idx) => ({ c, idx }))
    .filter(({ c }) => !INTERNAL_COLS.has(c.trim().toLowerCase()))
    .slice(0, 6)
    .map(({ idx }) => idx);

  const columns = keptIndices.map((idx) => rawCols[idx]);
  const rows: UnderlyingPreviewRow[] = rawRows.slice(0, limit).map((origRow, rowIdx) => {
    const personKey = data?.people?.[rowIdx] ?? null;
    const cells = keptIndices.map((colIdx) => {
      const col = rawCols[colIdx];
      const raw = origRow[colIdx] ?? "";
      const display = formatPreviewCell(raw, col, origRow, rawCols);
      const isNumeric = /^-?\d+(?:\.\d+)?$/.test(String(raw).trim());
      const href = cellLinkHref(col, String(raw), personKey);
      return { column: col, raw: String(raw), display, isNumeric, href };
    });

    const leadCell = cells.find((c) => !c.isNumeric && c.raw.trim()) ?? cells[0];
    const drillLabel = leadCell?.display || `Row ${rowIdx + 1}`;
    const drillHref = buildDrillDownAskHref(item, data, {
      focusPrompt: `Drill into "${drillLabel}" inside "${item.title}" and list the underlying records`,
    });

    return {
      index: rowIdx,
      cells,
      drillLabel,
      drillHref,
    };
  });

  return { columns, rows };
}

/** Pure: compute an inline benchmark / period comparison snapshot from real plotted values. */
export function computeBenchmarkSnapshot(data?: InsightResult | null): BenchmarkSnapshot | null {
  const drawn = data?.drawn;
  if (!drawn) return null;
  const labels = drawn.panels?.length ? drawn.panels[0]?.labels ?? [] : drawn.labels ?? [];
  const series = drawn.panels?.length ? drawn.panels[0]?.series?.[0] : drawn.series?.[0];
  if (!series || labels.length < 2) return null;

  const pts: { label: string; value: number }[] = [];
  for (let i = 0; i < labels.length; i++) {
    const v = series.values[i];
    if (typeof v === "number" && Number.isFinite(v)) {
      pts.push({ label: String(labels[i]), value: v });
    }
  }
  if (pts.length < 2) return null;

  const latest = pts[pts.length - 1];
  const prior = pts[pts.length - 2];
  const sum = pts.reduce((acc, p) => acc + p.value, 0);
  const averageValue = sum / pts.length;
  const minValue = Math.min(...pts.map((p) => p.value));
  const maxValue = Math.max(...pts.map((p) => p.value));
  const deltaVsPriorPct = prior.value !== 0 ? ((latest.value - prior.value) / Math.abs(prior.value)) * 100 : null;
  const deltaVsAvgPct = averageValue !== 0 ? ((latest.value - averageValue) / Math.abs(averageValue)) * 100 : null;
  const panelTitle = drawn.panels?.[0]?.title?.trim().toUpperCase();
  const currency =
    (panelTitle && CURRENCY_CODE_RE.test(panelTitle) ? panelTitle : null) ??
    (drawn.currency && CURRENCY_CODE_RE.test(drawn.currency.toUpperCase()) ? drawn.currency.toUpperCase() : null);

  return {
    latestLabel: latest.label,
    latestValue: latest.value,
    priorLabel: prior.label,
    priorValue: prior.value,
    averageValue,
    minValue,
    maxValue,
    deltaVsPriorPct,
    deltaVsAvgPct,
    currency,
    periodCount: pts.length,
  };
}

/**
 * Compact inline Benchmark & Dual-Currency Comparison strip toggled from a tile's Genie quick chips.
 */
export function BenchmarkCompareStrip({
  item,
  data,
  mode,
  onClose,
}: {
  item: InsightInfo;
  data: InsightResult;
  mode: "benchmark" | "currency";
  onClose: () => void;
}) {
  const snap = useMemo(() => computeBenchmarkSnapshot(data), [data]);
  const currency = useMemo(() => detectTileCurrency(item, data), [item, data]);
  const dual = useMemo(
    () =>
      snap && snap.currency
        ? computeDualCurrencyDisplay(snap.latestValue, snap.currency, {
            fxRateUsdToCad: currency.fxRateUsdToCad,
            fxSourceLabel: currency.fxSourceLabel,
            erpBasis: currency.erpBasis,
            compact: false,
          })
        : null,
    [snap, currency],
  );

  return (
    <div
      data-testid={`tile-compare-strip-${item.id}`}
      className="rounded-lg border border-border/80 bg-surface/50 px-3 py-2 text-[12px]"
    >
      <div className="flex items-center justify-between gap-2 pb-1">
        <span className="inline-flex items-center gap-1.5 font-medium text-fg">
          {mode === "currency" ? (
            <>
              <DollarSign className="size-3.5 text-accent" strokeWidth={2} aria-hidden />
              CAD / USD comparison
            </>
          ) : (
            <>
              <BarChart3 className="size-3.5 text-accent" strokeWidth={2} aria-hidden />
              Benchmark vs period average
            </>
          )}
        </span>
        <button
          type="button"
          onClick={onClose}
          className="text-[11.5px] text-muted hover:text-fg cursor-pointer"
        >
          Hide
        </button>
      </div>
      {mode === "currency" ? (
        dual ? (
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3 tabular-nums">
            <div>
              <span className="block text-[11px] text-faint">Functional ({dual.primaryCurrency})</span>
              <span className="font-semibold text-fg">{dual.primaryFormatted}</span>
            </div>
            <div>
              <span className="block text-[11px] text-faint">Converted ({dual.counterpartCurrency})</span>
              <span className="font-semibold text-fg">~{dual.counterpartFormatted}</span>
            </div>
            <div>
              <span className="block text-[11px] text-faint">Rate basis</span>
              <span className="text-muted">{dual.rateLabel}</span>
            </div>
          </div>
        ) : (
          <p className="text-muted">
            {currency.currencies.length > 1
              ? `This tile already separates ${currency.currencies.join(" and ")} panels without mixing currencies (${currency.fxSourceLabel}).`
              : "No single-currency monetary figure is plotted on this tile to convert."}
          </p>
        )
      ) : snap ? (
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 tabular-nums">
          <div>
            <span className="block text-[11px] text-faint">Latest ({snap.latestLabel})</span>
            <span className="font-semibold text-fg">
              {snap.latestValue.toLocaleString("en-CA", { maximumFractionDigits: 2 })}
              {snap.currency ? ` ${snap.currency}` : ""}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-faint">{snap.periodCount}-period avg</span>
            <span className="font-semibold text-fg">
              {snap.averageValue.toLocaleString("en-CA", { maximumFractionDigits: 2 })}
              {snap.currency ? ` ${snap.currency}` : ""}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-faint">vs Average</span>
            <span className={cn("font-semibold", snap.deltaVsAvgPct != null && snap.deltaVsAvgPct < 0 ? "text-late" : "text-ok")}>
              {snap.deltaVsAvgPct === null
                ? "n/a"
                : `${snap.deltaVsAvgPct >= 0 ? "+" : ""}${snap.deltaVsAvgPct.toFixed(1)}%`}
            </span>
          </div>
          <div>
            <span className="block text-[11px] text-faint">Range (min – max)</span>
            <span className="text-muted">
              {snap.minValue.toLocaleString("en-CA", { maximumFractionDigits: 1 })} –{" "}
              {snap.maxValue.toLocaleString("en-CA", { maximumFractionDigits: 1 })}
            </span>
          </div>
        </div>
      ) : (
        <p className="text-muted">Need at least 2 plotted periods to benchmark against average.</p>
      )}
    </div>
  );
}

/**
 * Full Databricks Genie-grade "How this was calculated" Glass-Box Inspector for any KPI or chart tile.
 * Shows:
 * 1. Plain-English Formula & Scope (included/excluded, date window, entity scope, Dual CAD/USD currency basis)
 * 2. Exact Query / SQL & Source Freshness (clickable source tables + copyable SQL)
 * 3. Clickable Underlying Records Preview (top contributing rows with links to Records/Team/Ask)
 * 4. 1-Click "Ask / Drill Down on this" carrying full metric, filter, date window, and SQL context
 */
export function GlassBoxInspector({
  item,
  data,
  headlineValue,
  filtered = false,
  activeFilters,
  onResetFilters,
  onOpenTable,
  onExplainDriver,
  onApplyInlineFilters,
  onSubmitFeedback,
  onRefresh,
  onDownloadCsv,
  refreshing = false,
  advanced = false,
  children,
}: {
  /** More of the calculation from the card (the builder's editable filters and stored check). */
  children?: React.ReactNode;
  /** Owner/Team readers: the source tables and the SQL are shown (pilot 12-02: staff never see
   *  raw SQL or table names; they get the plain formula, window, currency and the records). */
  advanced?: boolean;
  item: InsightInfo;
  data: InsightResult;
  headlineValue?: number | null;
  filtered?: boolean;
  activeFilters?: readonly string[];
  onResetFilters?: () => void;
  onOpenTable?: () => void;
  onExplainDriver?: (prompt: string) => void;
  onApplyInlineFilters?: (selection: InlineFilterSelection) => void;
  onSubmitFeedback?: (payload: { action: GlassBoxFeedbackAction; reason: string; item: InsightInfo }) => Promise<void> | void;
  onRefresh?: () => void;
  onDownloadCsv?: (csv: string, filename: string) => void;
  refreshing?: boolean;
}) {
  const [copiedSql, setCopiedSql] = useState(false);
  const [copiedMarkdown, setCopiedMarkdown] = useState(false);
  const [downloadedCsv, setDownloadedCsv] = useState(false);
  const [sqlVisible, setSqlVisible] = useState(true);
  const [windowFilter, setWindowFilter] = useState<InlineWindowFilter>("all");
  const [currencyDisplay, setCurrencyDisplay] = useState<InlineCurrencyDisplay>("both");

  const checkId = item.measure ? `measure_check_${item.measure.id}` : `tile_check_${item.id}`;
  const [verdict, setVerdict] = useState<"verified" | "flagged" | null>(() => readBenchmarkVerdict(checkId));
  const [feedbackDrawer, setFeedbackDrawer] = useState<"fix" | "review" | null>(null);
  const [feedbackReason, setFeedbackReason] = useState("");
  const [feedbackSaving, setFeedbackSaving] = useState(false);
  const [feedbackStatus, setFeedbackStatus] = useState<string | null>(null);

  const scope = useMemo(() => deriveGlassBoxScope(item, data, { advanced }), [item, data, advanced]);
  const checks = useContext(MeasureChecksContext);
  const trustTier = useMemo(() => deriveTrustTier(item, item.measure ? checks.get(item.measure.id) : null), [item, checks]);
  const trust = trustWords(item, item.measure ? checks.get(item.measure.id) : null);
  const inlineActiveFilters = useMemo(() => {
    const extras: string[] = [...(activeFilters ?? [])];
    if (windowFilter !== "all") {
      const opt = INLINE_WINDOW_OPTIONS.find((o) => o.id === windowFilter);
      if (opt) extras.push(`Window = ${opt.label}`);
    }
    if (currencyDisplay !== "both") {
      extras.push(`Currency view = ${currencyDisplay}`);
    }
    return extras;
  }, [activeFilters, windowFilter, currencyDisplay]);
  const hasInlineEdits = windowFilter !== "all" || currencyDisplay !== "both";
  const predicates = useMemo(
    () => extractActivePredicates(item, data, { filtered: filtered || hasInlineEdits, activeFilters: inlineActiveFilters }),
    [item, data, filtered, hasInlineEdits, inlineActiveFilters],
  );
  const preview = useMemo(() => extractUnderlyingPreviewRows(item, data, 6), [item, data]);
  const exportData = useMemo(() => extractExportableRecords(data), [data]);
  const inlinePrompt = useMemo(
    () => buildInlineFilterPrompt(item, windowFilter, currencyDisplay),
    [item, windowFilter, currencyDisplay],
  );
  const drillHref = useMemo(
    () => buildDrillDownAskHref(item, data, { activeFilters, windowFilter, currencyDisplay, advanced }),
    [item, data, activeFilters, windowFilter, currencyDisplay],
  );

  const effectiveAmount = useMemo(() => {
    if (typeof headlineValue === "number" && Number.isFinite(headlineValue)) return headlineValue;
    const snap = computeBenchmarkSnapshot(data);
    return snap?.latestValue ?? null;
  }, [headlineValue, data]);

  const singleCurrencyConversion = useMemo(() => {
    if (currencyDisplay === "both" || effectiveAmount === null || !scope.currency.primary) return null;
    const dual = computeDualCurrencyDisplay(effectiveAmount, scope.currency.primary, {
      fxRateUsdToCad: scope.currency.fxRateUsdToCad,
      fxSourceLabel: scope.currency.fxSourceLabel,
      erpBasis: scope.currency.erpBasis,
      compact: true,
    });
    if (!dual) return null;
    if (dual.primaryCurrency === currencyDisplay) {
      return { formatted: dual.primaryFormatted, note: scope.currency.erpBasis ?? "Functional currency" };
    }
    return { formatted: `~${dual.counterpartFormatted}`, note: dual.rateLabel };
  }, [currencyDisplay, effectiveAmount, scope.currency]);

  const handleFeedback = async (action: GlassBoxFeedbackAction, rawReason = "") => {
    const reason = rawReason.trim();
    setFeedbackSaving(true);
    setFeedbackStatus(null);
    const nextStatus = action === "accurate" ? "verified" : "flagged";
    writeBenchmarkVerdict(checkId, nextStatus);
    setVerdict(nextStatus);
    setFeedbackDrawer(null);

    const tag = action === "accurate" ? "Accurate" : action === "fix" ? "Fix it" : "Request review";
    const note =
      action === "accurate"
        ? `[Accurate] Verified chart "${item.title}" (${item.id})`
        : `[${tag}] Chart "${item.title}" (${item.id}): ${reason || (action === "review" ? "Requested owner review" : "Number needs fix")}`;

    try {
      if (onSubmitFeedback) {
        await onSubmitFeedback({ action, reason, item });
      } else if (typeof sendNoteFeedback === "function") {
        await sendNoteFeedback({
          kind: "page",
          label: item.title,
          note,
          page: `/insights#insight-${item.id}`,
        });
      }
      setFeedbackStatus(
        action === "accurate"
          ? "Marked accurate and saved to Benchmarks."
          : action === "fix"
            ? "Logged fix request to Feedback and Benchmarks."
            : "Sent for owner review in Feedback and Benchmarks.",
      );
    } catch {
      setFeedbackStatus(
        action === "accurate"
          ? "Marked accurate in Benchmarks."
          : action === "fix"
            ? "Flagged for fix in Benchmarks."
            : "Flagged for review in Benchmarks.",
      );
    } finally {
      setFeedbackSaving(false);
      setFeedbackReason("");
    }
  };

  const copySql = async () => {
    if (!data.sql) return;
    try {
      await navigator.clipboard.writeText(data.sql);
      setCopiedSql(true);
      window.setTimeout(() => setCopiedSql(false), 1800);
    } catch {
      // clipboard unavailable
    }
  };

  const downloadRecordsCsv = () => {
    if (exportData.columns.length === 0 || exportData.rows.length === 0) return;
    const csv = buildRecordsCsv(exportData.columns, exportData.rows);
    const filename = csvDownloadFileName(item.title);
    if (onDownloadCsv) {
      onDownloadCsv(csv, filename);
    } else if (typeof window !== "undefined" && typeof URL.createObjectURL === "function") {
      const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    }
    setDownloadedCsv(true);
    window.setTimeout(() => setDownloadedCsv(false), 1800);
  };

  const copyRecordsMarkdown = async () => {
    if (exportData.columns.length === 0 || exportData.rows.length === 0) return;
    const md = buildRecordsMarkdownTable(exportData.columns, exportData.rows);
    try {
      await navigator.clipboard.writeText(md);
      setCopiedMarkdown(true);
      window.setTimeout(() => setCopiedMarkdown(false), 1800);
    } catch {
      // clipboard unavailable
    }
  };

  const portTileToAsk = (prompt?: string) => {
    const matchQuery = prompt
      ? prompt
      : `Analyze "${item.title}": explain the top drivers and underlying records`;
    portToAsk(
      insightTilePortPayload(
        { id: item.id, title: item.title, group: item.group, about: scope.formula },
        data,
        {
          autoSubmit: true,
          matchQuery,
        },
      ),
    );
  };

  return (
    <section
      aria-label={`How ${item.title} was calculated`}
      data-testid={`glass-box-inspector-${item.id}`}
      className="space-y-3 rounded-lg border border-border-strong/70 bg-surface/55 p-3 text-[12px]"
    >
      {/* Header + the trust label */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 pb-2">
        <div className="flex flex-wrap items-center gap-1.5">
          <HelpCircle className="size-3.5 shrink-0 text-accent" strokeWidth={2} aria-hidden />
          <span className="font-semibold text-fg">How this was calculated</span>
          <span
            data-testid={`glass-box-trust-tier-${item.id}`}
            data-trust-tier={trustTier.kind}
            title={trustTier.detail}
            className={cn(
              "inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[11px] font-medium",
              trust.tone === "trusted" ? "border-ok/35 bg-ok/10 text-ok" : trust.tone === "differs" ? "border-late/35 text-late" : "border-border bg-bg text-muted",
            )}
          >
            {trust.tone === "trusted" && <ShieldCheck className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />}
            <span>{trust.note ? `${trust.label} · ${trust.note}` : trust.label}</span>
          </span>
        </div>
      </div>
      {/* what the trust label rests on, in words: the check, or why there is none */}
      <p className="text-[11.5px] leading-5 text-muted" data-testid={`glass-box-trust-why-${item.id}`}>
        {trustTier.detail}
      </p>

      {/* 1. Plain-English Formula & Scope */}
      <div className="space-y-2" data-testid={`glass-box-formula-${item.id}`}>
        <p className="leading-5 text-fg">{scope.formula}</p>
        <div className="flex flex-wrap items-center gap-1.5 text-[11.5px]">
          <span className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-muted">
            <span className="text-faint">Scope:</span>
            <span className="font-medium text-fg">{scope.entityScope}</span>
          </span>
          {scope.dateWindow && (
            <span
              data-testid={`glass-box-window-${item.id}`}
              className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-muted tabular-nums"
            >
              <span className="text-faint">Window:</span>
              <span className="font-medium text-fg">{scope.dateWindow}</span>
            </span>
          )}
          {scope.currency.isMonetary && (
            singleCurrencyConversion ? (
              <span
                data-testid={`glass-box-currency-${item.id}`}
                className="inline-flex flex-wrap items-center gap-1 rounded-md border border-accent/40 bg-accent-soft px-2 py-0.5 text-[11px] font-medium text-fg tabular-nums"
              >
                <DollarSign className="size-3 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                <span>{singleCurrencyConversion.formatted}</span>
                <span className="text-[10px] text-muted">({singleCurrencyConversion.note})</span>
              </span>
            ) : effectiveAmount !== null && scope.currency.primary ? (
              <DualCurrencyBadge
                amount={effectiveAmount}
                currency={scope.currency.primary}
                fxRateUsdToCad={scope.currency.fxRateUsdToCad}
                fxSourceLabel={scope.currency.fxSourceLabel}
                erpBasis={scope.currency.erpBasis}
                testId={`glass-box-currency-${item.id}`}
              />
            ) : (
              <span
                data-testid={`glass-box-currency-${item.id}`}
                className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-muted"
              >
                <DollarSign className="size-3 text-accent" strokeWidth={2} aria-hidden />
                <span className="font-medium text-fg">
                  {scope.currency.currencies.length > 0
                    ? scope.currency.currencies.join(" / ")
                    : "Currency not specified"}
                </span>
                {scope.currency.erpBasis && <span className="text-faint">· {scope.currency.erpBasis}</span>}
              </span>
            )
          )}
        </div>

        {/* Active Filter & Predicate Transparency + Editable Inline Filter Pills */}
        <div
          data-testid={`glass-box-predicates-${item.id}`}
          className="space-y-2 rounded-md border border-border/75 bg-bg/75 px-2.5 py-2 text-[11.5px]"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="inline-flex items-center gap-1 font-medium text-fg">
              <Filter className="size-3 shrink-0 text-accent" strokeWidth={2} aria-hidden />
              <span>Active filters &amp; predicates</span>
              {(filtered || hasInlineEdits) && (
                <span className="rounded-md border border-accent/35 bg-accent-soft px-1.5 py-0.5 text-[10px] font-semibold text-accent">
                  Ad-hoc filter active
                </span>
              )}
            </span>
            <div className="flex flex-wrap items-center gap-1.5">
              {((filtered && onResetFilters) || hasInlineEdits) && (
                <button
                  type="button"
                  onClick={() => {
                    setWindowFilter("all");
                    setCurrencyDisplay("both");
                    onResetFilters?.();
                  }}
                  data-testid={`glass-box-reset-filters-${item.id}`}
                  className="inline-flex h-5 items-center gap-1 rounded-md border border-border bg-surface px-1.5 text-[10.5px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                >
                  <RotateCw className="size-2.5 shrink-0" strokeWidth={2} aria-hidden />
                  Reset filters
                </button>
              )}
            </div>
          </div>

          {predicates.length > 0 ? (
            <div className="flex flex-wrap items-center gap-1.5">
              {predicates.map((chip) => (
                <span
                  key={chip.id}
                  data-testid={`glass-box-predicate-chip-${item.id}`}
                  data-predicate-kind={chip.kind}
                  className={cn(
                    "inline-flex items-center gap-1 rounded-md border px-2 py-0.5 text-[11px]",
                    chip.kind === "exclusion"
                      ? "border-border bg-surface text-muted"
                      : "border-border/80 bg-surface/70 text-fg",
                  )}
                >
                  <span className="text-faint">{chip.label}:</span>
                  <span className="font-medium">{chip.value}</span>
                </span>
              ))}
            </div>
          ) : (
            <p className="text-[11px] text-muted">
              Full available history (no extra filter predicates applied).
            </p>
          )}

          {/* Editable Inline Filter Pills (Date window + Currency display + Apply in Ask / Re-run) */}
          <div
            data-testid={`glass-box-inline-filters-${item.id}`}
            className="flex flex-wrap items-center justify-between gap-2 border-t border-border/60 pt-2"
          >
            <div className="flex flex-wrap items-center gap-2">
              <div
                role="group"
                aria-label="Quick date window filter"
                className="inline-flex flex-wrap items-center gap-1"
              >
                <span className="text-[10.5px] font-medium text-faint">Window:</span>
                {INLINE_WINDOW_OPTIONS.map((opt) => {
                  const active = windowFilter === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      aria-pressed={active}
                      onClick={() => setWindowFilter(opt.id)}
                      data-testid={`glass-box-filter-window-${item.id}-${opt.id}`}
                      className={cn(
                        "inline-flex h-5 items-center rounded border px-1.5 text-[10.5px] font-medium transition-colors cursor-pointer",
                        active
                          ? "border-fg bg-fg text-bg"
                          : "border-border bg-surface text-muted hover:border-border-strong hover:text-fg",
                      )}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>

              {scope.currency.isMonetary && (
                <div
                  role="group"
                  aria-label="Currency display toggle"
                  className="inline-flex flex-wrap items-center gap-1"
                >
                  <span className="text-[10.5px] font-medium text-faint">Display:</span>
                  {INLINE_CURRENCY_OPTIONS.map((opt) => {
                    const active = currencyDisplay === opt.id;
                    return (
                      <button
                        key={opt.id}
                        type="button"
                        aria-pressed={active}
                        onClick={() => setCurrencyDisplay(opt.id)}
                        data-testid={`glass-box-filter-currency-${item.id}-${opt.id}`}
                        className={cn(
                          "inline-flex h-5 items-center rounded border px-1.5 text-[10.5px] font-medium transition-colors cursor-pointer",
                          active
                            ? "border-accent bg-accent-soft text-accent"
                            : "border-border bg-surface text-muted hover:border-border-strong hover:text-fg",
                        )}
                      >
                        {opt.label}
                      </button>
                    );
                  })}
                </div>
              )}
            </div>

            <div className="flex flex-wrap items-center gap-1.5">
              {(onApplyInlineFilters || onExplainDriver) && (
                <button
                  type="button"
                  onClick={() => {
                    if (onApplyInlineFilters) {
                      onApplyInlineFilters({ windowFilter, currencyDisplay, prompt: inlinePrompt });
                    } else {
                      onExplainDriver?.(inlinePrompt);
                    }
                  }}
                  data-testid={`glass-box-apply-rerun-${item.id}`}
                  className="inline-flex h-6 items-center gap-1 rounded-md border border-border-strong bg-surface px-2 text-[11px] font-medium text-fg transition-colors hover:bg-hover cursor-pointer"
                >
                  <RotateCw className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                  Re-run
                </button>
              )}
              <Link
                prefetch={false}
                href={drillHref}
                onClick={() => portTileToAsk(inlinePrompt)}
                data-testid={`glass-box-apply-ask-${item.id}`}
                className="inline-flex h-6 items-center gap-1 rounded-md border border-accent/40 bg-accent-soft px-2 text-[11px] font-medium text-accent transition-colors hover:border-accent"
              >
                <span>Apply in Ask</span>
                <ArrowUpRight className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              </Link>
            </div>
          </div>
        </div>

        {/* what it reads is the filter list above; what the definition leaves out is said once, plainly */}
        {scope.excludedRules.length > 0 && (
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11.5px] text-muted">
            {scope.excludedRules.length > 0 && (
              <span data-testid={`glass-box-excluded-${item.id}`}>
                Left out by definition: {scope.excludedRules.join(" · ")}
              </span>
            )}
          </div>
        )}
      </div>

      {/* 2. Source Tables, Freshness & Copyable SQL: owner/Team readers only */}
      {advanced && <div className="space-y-1.5 rounded-md border border-border/80 bg-bg/85 p-2.5" data-testid={`glass-box-lineage-${item.id}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5 text-[11.5px]">
            <span className="inline-flex items-center gap-1 font-medium text-fg">
              <Database className="size-3 shrink-0 text-faint" strokeWidth={2} aria-hidden />
              Sources:
            </span>
            {scope.sources.length > 0 ? (
              scope.sources.map((src) => (
                <Link
                  key={src}
                  prefetch={false}
                  href={recordsHrefFor(src, scope.entityScope)}
                  className="inline-flex items-center rounded border border-border bg-surface px-1.5 py-0.5 font-mono text-[11px] text-fg hover:border-border-strong hover:text-accent"
                >
                  {src}
                </Link>
              ))
            ) : (
              <span className="text-muted">Governed view metadata</span>
            )}
            {scope.freshnessParts.length > 0 && (
              <span className="text-faint tabular-nums" data-testid={`glass-box-freshness-${item.id}`}>
                · {scope.freshnessParts.join(" · ")}
              </span>
            )}
          </div>

          {data.sql && (
            <div className="flex items-center gap-1.5">
              <button
                type="button"
                onClick={() => setSqlVisible((v) => !v)}
                className="text-[11.5px] font-medium text-accent hover:underline cursor-pointer"
              >
                {sqlVisible ? "Hide SQL" : "Show SQL"}
              </button>
              <button
                type="button"
                onClick={() => void copySql()}
                data-testid={`glass-box-copy-sql-${item.id}`}
                className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
              >
                {copiedSql ? (
                  <>
                    <Check className="size-3 text-ok" strokeWidth={2.2} aria-hidden />
                    Copied
                  </>
                ) : (
                  <>
                    <Copy className="size-3" strokeWidth={2} aria-hidden />
                    Copy SQL
                  </>
                )}
              </button>
            </div>
          )}
        </div>

        {data.sql && sqlVisible && (
          <pre
            data-testid={`glass-box-sql-${item.id}`}
            className="max-h-40 overflow-auto whitespace-pre-wrap rounded border border-border/80 bg-surface p-2 font-mono text-[11px] leading-relaxed text-fg"
          >
            {data.sql}
          </pre>
        )}
      </div>}
      {children}

      {!advanced && scope.freshnessParts.length > 0 && (
        <p className="text-[11.5px] text-faint tabular-nums" data-testid={`glass-box-freshness-${item.id}`}>
          {scope.freshnessParts.join(" · ")}
        </p>
      )}

      {/* 3. Underlying Records Preview (Clickable) + Instant Client-Side CSV / Markdown Export */}
      <div className="space-y-1.5" data-testid={`glass-box-records-${item.id}`}>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="inline-flex items-center gap-1.5 text-[11.5px] font-medium text-fg">
            <Table2 className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
            Underlying records preview ({preview.rows.length}
            {scope.rowCount > preview.rows.length ? ` of ${scope.rowCount.toLocaleString()}` : ""})
          </span>
          <div className="flex flex-wrap items-center gap-1.5">
            {exportData.rows.length > 0 && (
              <>
                <button
                  type="button"
                  onClick={downloadRecordsCsv}
                  data-testid={`glass-box-download-csv-${item.id}`}
                  title="Instant client-side CSV download (no server wait)"
                  className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                >
                  {downloadedCsv ? (
                    <>
                      <Check className="size-3 text-ok" strokeWidth={2.2} aria-hidden />
                      Downloaded
                    </>
                  ) : (
                    <>
                      <Download className="size-3" strokeWidth={2} aria-hidden />
                      Download CSV
                    </>
                  )}
                </button>
                <button
                  type="button"
                  onClick={() => void copyRecordsMarkdown()}
                  data-testid={`glass-box-copy-md-${item.id}`}
                  title="Copy rows as a Markdown table"
                  className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                >
                  {copiedMarkdown ? (
                    <>
                      <Check className="size-3 text-ok" strokeWidth={2.2} aria-hidden />
                      Copied table
                    </>
                  ) : (
                    <>
                      <Copy className="size-3" strokeWidth={2} aria-hidden />
                      Copy Markdown
                    </>
                  )}
                </button>
              </>
            )}
            {onExplainDriver && (
              <button
                type="button"
                onClick={() => onExplainDriver(`Explain the top driver behind "${item.title}"`)}
                className="text-[11.5px] font-medium text-accent hover:underline cursor-pointer"
              >
                Explain top driver
              </button>
            )}
            {onOpenTable && scope.rowCount > preview.rows.length && (
              <button
                type="button"
                onClick={onOpenTable}
                className="text-[11.5px] font-medium text-muted hover:text-fg cursor-pointer"
              >
                View full table
              </button>
            )}
          </div>
        </div>

        {preview.rows.length === 0 ? (
          <p className="rounded-md border border-border/60 bg-bg px-2.5 py-2 text-[11.5px] text-muted">
            0 underlying rows matched the active scope.
          </p>
        ) : (
          <div className="max-h-48 overflow-auto rounded-md border border-border/80 bg-bg">
            <table className="w-full border-collapse text-left text-[11.5px]">
              <thead className="sticky top-0 bg-surface text-muted">
                <tr className="border-b border-border/80">
                  {preview.columns.map((col) => (
                    <th key={col} className="px-2 py-1 font-medium whitespace-nowrap">
                      {col.replace(/_/g, " ")}
                    </th>
                  ))}
                  <th className="px-2 py-1 text-right font-medium whitespace-nowrap">Inspect</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border/50">
                {preview.rows.map((row) => (
                  <tr key={row.index} className="hover:bg-hover/40">
                    {row.cells.map((cell, ci) => (
                      <td
                        key={`${row.index}-${ci}`}
                        className={cn(
                          "px-2 py-1 tabular-nums",
                          cell.isNumeric && "text-right whitespace-nowrap",
                        )}
                      >
                        {cell.href ? (
                          <Link
                            prefetch={false}
                            href={cell.href}
                            className="font-medium text-accent underline-offset-2 hover:underline"
                          >
                            {cell.display}
                          </Link>
                        ) : (
                          cell.display
                        )}
                      </td>
                    ))}
                    <td className="px-2 py-1 text-right whitespace-nowrap">
                      <Link
                        prefetch={false}
                        href={row.drillHref}
                        onClick={() => portTileToAsk(`Drill into "${row.drillLabel}" inside "${item.title}"`)}
                        className="inline-flex items-center gap-0.5 font-medium text-accent hover:underline"
                      >
                        <span>Drill</span>
                        <ExternalLink className="size-2.5 shrink-0" aria-hidden />
                      </Link>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>

      {/* 4. Databricks-Style Accuracy Feedback Loop: Accurate / Fix it / Request review */}
      <div
        data-testid={`glass-box-feedback-${item.id}`}
        className="space-y-2 border-t border-border/70 pt-2.5"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="text-[11.5px] font-medium text-muted">
            Does this number match your ledger?
          </span>
          <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label={`Verify ${item.title}`}>
            <button
              type="button"
              disabled={feedbackSaving}
              aria-pressed={verdict === "verified"}
              onClick={() => void handleFeedback("accurate")}
              data-testid={`glass-box-fb-accurate-${item.id}`}
              className={cn(
                "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer disabled:opacity-50",
                verdict === "verified"
                  ? "border-ok/40 bg-ok/10 text-ok"
                  : "border-border bg-bg text-fg hover:border-border-strong hover:bg-hover",
              )}
            >
              <ThumbsUp className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              Accurate
            </button>
            <button
              type="button"
              disabled={feedbackSaving}
              aria-expanded={feedbackDrawer === "fix"}
              onClick={() => setFeedbackDrawer((cur) => (cur === "fix" ? null : "fix"))}
              data-testid={`glass-box-fb-fix-${item.id}`}
              className={cn(
                "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer disabled:opacity-50",
                feedbackDrawer === "fix"
                  ? "border-late/40 bg-late/10 text-late"
                  : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
              )}
            >
              <Wrench className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              Fix it
            </button>
            <button
              type="button"
              disabled={feedbackSaving}
              aria-expanded={feedbackDrawer === "review"}
              onClick={() => setFeedbackDrawer((cur) => (cur === "review" ? null : "review"))}
              data-testid={`glass-box-fb-review-${item.id}`}
              className={cn(
                "inline-flex h-6 items-center gap-1 rounded-md border px-2 text-[11px] font-medium transition-colors cursor-pointer disabled:opacity-50",
                feedbackDrawer === "review"
                  ? "border-warn/40 bg-warn-soft text-warn"
                  : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
              )}
            >
              <Flag className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              Request review
            </button>
          </div>
        </div>

        {feedbackDrawer && (
          <form
            data-testid={`glass-box-fb-form-${item.id}`}
            onSubmit={(e) => {
              e.preventDefault();
              void handleFeedback(feedbackDrawer, feedbackReason);
            }}
            className="space-y-1.5 rounded-md border border-border bg-bg p-2"
          >
            {feedbackDrawer === "fix" && (
              <div className="flex flex-wrap items-center gap-1">
                {GLASS_BOX_FIX_REASONS.map((preset) => (
                  <button
                    key={preset}
                    type="button"
                    onClick={() => setFeedbackReason(preset)}
                    className="inline-flex h-5 items-center rounded border border-border/80 bg-surface px-1.5 text-[10.5px] text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                  >
                    {preset}
                  </button>
                ))}
              </div>
            )}
            <div className="flex flex-wrap items-center gap-1.5">
              <input
                type="text"
                value={feedbackReason}
                onChange={(e) => setFeedbackReason(e.target.value)}
                data-testid={`glass-box-fb-reason-${item.id}`}
                aria-label={feedbackDrawer === "fix" ? "Describe what needs fixing" : "Optional review note"}
                placeholder={
                  feedbackDrawer === "fix"
                    ? "1-line reason: what number or filter looks off?"
                    : "Optional note for the measure owner..."
                }
                className="h-7 min-w-[200px] flex-1 rounded border border-border bg-surface/50 px-2 text-[11.5px] text-fg outline-none placeholder:text-faint focus:border-accent"
              />
              <button
                type="submit"
                disabled={feedbackSaving || (feedbackDrawer === "fix" && !feedbackReason.trim())}
                data-testid={`glass-box-fb-submit-${item.id}`}
                className="inline-flex h-7 items-center rounded-md bg-fg px-2.5 text-[11.5px] font-medium text-bg hover:opacity-90 disabled:opacity-45 cursor-pointer"
              >
                {feedbackDrawer === "fix" ? "Submit fix" : "Send for review"}
              </button>
              <button
                type="button"
                onClick={() => {
                  setFeedbackDrawer(null);
                  setFeedbackReason("");
                }}
                className="inline-flex h-7 items-center rounded-md border border-border px-2 text-[11.5px] text-muted hover:text-fg cursor-pointer"
              >
                Cancel
              </button>
            </div>
          </form>
        )}

        {feedbackStatus && (
          <p
            role="status"
            data-testid={`glass-box-fb-status-${item.id}`}
            className="inline-flex items-center gap-1 text-[11.5px] text-muted"
          >
            <Check className="size-3 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
            <span>{feedbackStatus}</span>
          </p>
        )}
      </div>
    </section>
  );
}
