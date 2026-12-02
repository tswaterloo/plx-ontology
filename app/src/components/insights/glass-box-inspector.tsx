"use client";

import {
  AlertTriangle,
  ArrowUpRight,
  BarChart3,
  Check,
  CheckCircle2,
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
  Sparkles,
  Table2,
  ThumbsUp,
  Wrench,
} from "@/lib/icons";
import Link from "next/link";
import { createContext, useContext, useMemo, useState } from "react";
import { extractSqlSources } from "@/components/insights/sql-lineage";
import { recordsHrefFor } from "@/components/insights/ontology-map";
import { sendNoteFeedback } from "@/lib/api";
import { insightTilePortPayload, portToAsk } from "@/lib/ask-port";
import { cn } from "@/lib/cn";
import { ago, formatDate } from "@/lib/format";
import type { InsightInfo, InsightResult, MeasureInfo } from "@/lib/types";

/** Reference USD -> CAD conversion factor used ONLY with an explicit reference attribution label when live FX is not in the result. */
export const DEFAULT_REFERENCE_USD_TO_CAD = 1.38;

const CURRENCY_CODE_RE = /^(CAD|USD|EUR|GBP|MXN)$/;
const INTERNAL_COLS = new Set(["row_count", "unread_cells"]);
const MONETARY_COL_RE =
  /(^|_)(value|amount|total|revenue|cost|price|balance|owed|spend|overdue|past_due|due|receivable|payable|invoiced|margin|profit|credit|debit|ar|ap)(_|$)/i;
const NON_MONEY_SUFFIX_RE = /(?:^|_)(pct|percent|days?|count|rate|ratio|hours?|qty|quantity|score|index|age|rank)$/i;
const PERSON_COL_RE = /^(?:person|who|busiest_person|owner|assignee|rep|buyer|planner)$/i;
const ENTITY_COL_RE = /^(?:customer|supplier|vendor|account|client|company|item|product|sku|batch|lot|po|so|order|invoice|order_number|po_number|so_number|invoice_number)$/i;
const DOC_NUMBER_RE = /\b(?:PO[- ]?\d{4,8}|SO[- ]?\d{5,10}|OR\d{6,12}|IN\d{6,12}|QT\d{6,12}|BC-\d{4,6}[A-Z]?)\b/i;

export interface CurrencyBasis {
  primary: string | null;
  currencies: string[];
  isMonetary: boolean;
  erpBasis: string | null;
  fxRateUsdToCad: number;
  fxSourceLabel: string;
}

export interface DualCurrencyConversion {
  primaryCurrency: string;
  primaryFormatted: string;
  counterpartCurrency: "CAD" | "USD";
  counterpartAmount: number;
  counterpartFormatted: string;
  rateLabel: string;
  erpBasis: string | null;
}

export interface GlassBoxScope {
  formula: string;
  dateWindow: string | null;
  entityScope: string;
  sources: string[];
  freshnessParts: string[];
  includedRules: string[];
  excludedRules: string[];
  currency: CurrencyBasis;
  rowCount: number;
  totalRows: number | null;
  truncated: boolean;
}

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

export type TrustTierKind = "verified_measure" | "measure" | "live_sql";

export interface TrustTierInfo {
  kind: TrustTierKind;
  label: string;
  badgeText: string;
  detail: string;
  version: string | null;
  owner: string | null;
  definedOn: string | null;
}

export interface ActivePredicateChip {
  id: string;
  kind: "window" | "entity" | "filter" | "currency" | "exclusion";
  label: string;
  value: string;
}

export type InspectStatus = "verified" | "check";

export interface InspectCheckItem {
  id: "date_range" | "row_count" | "data_hygiene" | "lineage_freshness";
  label: string;
  status: InspectStatus;
  detail: string;
}

export interface InspectReport {
  overall: InspectStatus;
  passedCount: number;
  totalCount: number;
  checks: InspectCheckItem[];
}

export type InlineWindowFilter = "all" | "30d" | "90d" | "ytd";
export type InlineCurrencyDisplay = "both" | "CAD" | "USD";

export interface InlineFilterSelection {
  windowFilter: InlineWindowFilter;
  currencyDisplay: InlineCurrencyDisplay;
  prompt: string;
}

export const INLINE_WINDOW_OPTIONS: readonly { id: InlineWindowFilter; label: string; promptText: string }[] = [
  { id: "30d", label: "Last 30d", promptText: "last 30 days" },
  { id: "90d", label: "Last 90d", promptText: "last 90 days" },
  { id: "ytd", label: "YTD", promptText: "year to date" },
  { id: "all", label: "All", promptText: "all available periods" },
];

export const INLINE_CURRENCY_OPTIONS: readonly { id: InlineCurrencyDisplay; label: string }[] = [
  { id: "both", label: "Both CAD & USD" },
  { id: "CAD", label: "CAD" },
  { id: "USD", label: "USD" },
];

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

/**
 * Pure: Databricks Genie-style automated SQL self-verification (`Inspect`) on a tile's live result.
 * Audits date range boundaries, row count & truncation, null/currency/exclusion hygiene, and source freshness.
 */
export function deriveInspectChecks(item: InsightInfo, data?: InsightResult | null): InspectReport {
  const scope = deriveGlassBoxScope(item, data);

  // 1. Date range boundaries
  const dateCheck: InspectCheckItem = scope.dateWindow
    ? {
        id: "date_range",
        label: "Date range",
        status: "verified",
        detail: scope.dateWindow,
      }
    : {
        id: "date_range",
        label: "Date range",
        status: "check",
        detail: "No explicit date range boundary",
      };

  // 2. Row count & truncation status
  let rowCheck: InspectCheckItem;
  if (scope.truncated) {
    rowCheck = {
      id: "row_count",
      label: "Row count",
      status: "check",
      detail: scope.totalRows
        ? `${scope.rowCount.toLocaleString()} of ${scope.totalRows.toLocaleString()} rows (truncated)`
        : `First ${scope.rowCount.toLocaleString()} rows shown (more omitted)`,
    };
  } else if (scope.rowCount === 0) {
    rowCheck = {
      id: "row_count",
      label: "Row count",
      status: "check",
      detail: "0 rows returned",
    };
  } else {
    const total = scope.totalRows ?? scope.rowCount;
    rowCheck = {
      id: "row_count",
      label: "Row count",
      status: "verified",
      detail: `${scope.rowCount.toLocaleString()} of ${total.toLocaleString()} ${total === 1 ? "row" : "rows"} · 0 silent truncation`,
    };
  }

  // 3. Null / missing-currency / excluded-row check
  const cols = data?.columns ?? [];
  const rows = data?.rows ?? [];
  let nullCells = 0;
  const auditedColIndices = cols
    .map((c, idx) => ({ c, idx }))
    .filter(
      ({ c }) =>
        !INTERNAL_COLS.has(c.trim().toLowerCase()) &&
        (/(?:^|_)(?:currency|currency_code|ccy|value|amount|total|revenue|cost|price|balance|count)$/i.test(c) ||
          MONETARY_COL_RE.test(c)),
    )
    .map(({ idx }) => idx);

  for (const r of rows.slice(0, 100)) {
    for (const ci of auditedColIndices) {
      const val = r[ci];
      if (val === null || val === undefined || String(val).trim() === "") {
        nullCells += 1;
      }
    }
  }
  const missingCurrency = scope.currency.isMonetary && scope.currency.currencies.length === 0;
  const hygieneIssues: string[] = [];
  if (missingCurrency) hygieneIssues.push("currency code missing");
  if (nullCells > 0) hygieneIssues.push(`${nullCells} null ${nullCells === 1 ? "value" : "values"}`);
  if (scope.excludedRules.length > 0) hygieneIssues.push(`excluded: ${scope.excludedRules[0]}`);

  const hygieneCheck: InspectCheckItem =
    hygieneIssues.length > 0
      ? {
          id: "data_hygiene",
          label: "Nulls & currency",
          status: "check",
          detail: hygieneIssues.join(" · "),
        }
      : {
          id: "data_hygiene",
          label: "Nulls & currency",
          status: "verified",
          detail:
            scope.currency.currencies.length > 0
              ? `0 nulls · ${scope.currency.currencies.join("/")} verified · 0 excluded`
              : "0 nulls · 0 excluded rows",
        };

  // 4. Source table lineage + freshness
  const hasSources = scope.sources.length > 0;
  const freshnessText = data?.read_at
    ? `refreshed ${ago(data.read_at)}`
    : data?.as_of || data?.drawn?.as_of
      ? `as of ${formatDate((data?.as_of ?? data?.drawn?.as_of)!, { short: true })}`
      : "";
  const sourceLabel = hasSources ? scope.sources.slice(0, 2).join(", ") : "";
  const lineageCheck: InspectCheckItem =
    hasSources && freshnessText
      ? {
          id: "lineage_freshness",
          label: "Lineage & freshness",
          status: "verified",
          detail: `${sourceLabel} · ${freshnessText}`,
        }
      : {
          id: "lineage_freshness",
          label: "Lineage & freshness",
          status: "check",
          detail: hasSources
            ? `${sourceLabel} · refresh timestamp missing`
            : freshnessText
              ? `Source table unspecified · ${freshnessText}`
              : "Source table and refresh timestamp missing",
        };

  const checks: InspectCheckItem[] = [dateCheck, rowCheck, hygieneCheck, lineageCheck];
  const passedCount = checks.filter((c) => c.status === "verified").length;
  return {
    overall: passedCount === checks.length ? "verified" : "check",
    passedCount,
    totalCount: checks.length,
    checks,
  };
}

/** Pure: build a clear natural-language prompt when a user edits inline window or currency filters. */
export function buildInlineFilterPrompt(
  item: InsightInfo,
  windowFilter: InlineWindowFilter,
  currencyDisplay: InlineCurrencyDisplay,
): string {
  const parts: string[] = [];
  if (windowFilter !== "all") {
    const opt = INLINE_WINDOW_OPTIONS.find((o) => o.id === windowFilter);
    if (opt) parts.push(`for ${opt.promptText}`);
  }
  if (currencyDisplay !== "both") {
    parts.push(`in ${currencyDisplay}`);
  }
  if (parts.length === 0) {
    return `Analyze "${item.title}": explain the top drivers and underlying records`;
  }
  return `Show "${item.title}" ${parts.join(" ")} and break down the main drivers`;
}

type ExcludedCount = NonNullable<InsightResult["excluded"]>[number];

/** The footnotes under a card for what its figure leaves out: a count of nothing says nothing; a count
 * that could not be read says so; the rest as a plain sentence ("587 orders held only in X are not counted"). */
export function excludedNotes(excluded: ExcludedCount[] | null | undefined): { parameter: string; text: string }[] {
  const out: { parameter: string; text: string }[] = [];
  for (const x of excluded ?? []) {
    const says = (x.says ?? "").trim();
    if (!says) continue;
    if (x.n === null || x.n === undefined) {
      out.push({ parameter: x.parameter, text: `Not included: ${says}${x.why ? ` (${x.why})` : ""}` });
    } else if (x.n > 0) {
      out.push({ parameter: x.parameter, text: `${x.n.toLocaleString()} ${says} ${x.n === 1 ? "is" : "are"} not counted` });
    }
  }
  return out;
}

/**
 * The tier as one short line for a card's face. Fails closed: "Trusted" only for an agreed
 * measure whose nightly check matched this very version (the server's word, ``checked.status``);
 * an agreed measure otherwise says plainly what the check did not do.
 */
export function trustFaceLabel(item: InsightInfo, checked?: MeasureChecked | null): { text: string; tone: "trusted" | "plain" } {
  const tier = deriveTrustTier(item, checked);
  if (tier.kind === "verified_measure") return { text: "Trusted", tone: "trusted" };
  if (tier.kind === "measure") {
    return { text: checked?.result === "differs" ? "Agreed measure · differs from check" : "Agreed measure · not checked yet", tone: "plain" };
  }
  return { text: "Custom query", tone: "plain" };
}

/** A small, quiet tier line on a chart card's face; its tooltip is the longer explanation. */
export function TrustFaceLine({ item }: { item: InsightInfo }) {
  const checks = useContext(MeasureChecksContext);
  const checked = item.measure ? checks.get(item.measure.id) : null;
  const tier = deriveTrustTier(item, checked);
  const face = trustFaceLabel(item, checked);
  return (
    <p
      className={`text-[11px] leading-4 ${face.tone === "trusted" ? "text-accent" : "text-muted"}`}
      data-testid={`trust-face-${item.id}`}
      data-tier={tier.kind}
      title={tier.detail}
    >
      {face.text}
    </p>
  );
}

const CSV_FORMULA_LEAD_RE = /^[=+\-@\t\r]/;
const NUMERIC_CELL_RE = /^-?\d+(?:\.\d+)?$/;

type MeasureChecked = NonNullable<MeasureInfo["checked"]>;

/** Each agreed measure's nightly number check (``InsightList.measures[].checked``), by id: the
 * dashboard provides it so a tile's badge says Trusted only when the check vouches for it. */
export const MeasureChecksContext = createContext<ReadonlyMap<string, MeasureChecked>>(new Map());

/**
 * Pure: the tile's trust tier (Genie's "trusted asset" mark), never a blanket verified:
 * - `verified_measure` (Trusted): an agreed measure whose nightly number check matched the
 *   database for this very definition version (the server ties the check to the version);
 * - `measure`: an agreed measure the check does not vouch for now, with why;
 * - `live_sql`: a statement that is not an agreed measure.
 */
export function deriveTrustTier(item: InsightInfo, checked?: MeasureChecked | null): TrustTierInfo {
  if (item.measure) {
    const version = item.measure.version?.trim() || null;
    const owner = item.measure.owner?.trim() || null;
    const definedOn = item.measure.defined_on?.trim() || null;
    const metaParts = [
      owner ? `Owner: ${owner}` : null,
      version ? `Version ${version}` : null,
      definedOn ? `Defined ${definedOn}` : null,
    ].filter(Boolean);
    const meta = metaParts.length ? ` (${metaParts.join(" · ")})` : "";
    if (checked?.status === "trusted") {
      return {
        kind: "verified_measure",
        label: "Trusted",
        badgeText: version ? `Trusted · ${version}` : "Trusted",
        detail: `An agreed measure${meta}. ${checked.why}`,
        version,
        owner,
        definedOn,
      };
    }
    return {
      kind: "measure",
      label: "Agreed measure, not verified",
      badgeText: "Agreed measure · not verified",
      detail: `An agreed measure${meta}. ${checked?.why ?? "Its nightly number check result is not available here."}`,
      version,
      owner,
      definedOn,
    };
  }
  return {
    kind: "live_sql",
    label: "Custom query",
    badgeText: "Custom query",
    detail: "A query written for this chart, not an agreed measure: no nightly check compares it with the database.",
    version: null,
    owner: null,
    definedOn: null,
  };
}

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

function formatFullMoney(amount: number, currency: string): string {
  return `${amount.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${currency}`;
}

function detectErpBasis(sources: readonly string[], sql?: string | null): string | null {
  const hay = `${sources.join(" ")} ${sql ?? ""}`.toLowerCase();
  if (/\bsage\b/.test(hay)) return "Sage ERP";
  if (/\bbc\b|business_central|biz\./.test(hay)) return "BC functional";
  if (/\bportal\b|app_/.test(hay)) return "Portal";
  return null;
}

/** Pure: inspect a tile's chart, rows, columns, and SQL to determine its exact currency basis. */
export function detectTileCurrency(item: InsightInfo, data?: InsightResult | null): CurrencyBasis {
  const found: string[] = [];
  const add = (raw?: string | null) => {
    const code = String(raw ?? "").trim().toUpperCase();
    if (CURRENCY_CODE_RE.test(code) && !found.includes(code)) {
      found.push(code);
    }
  };

  add(data?.drawn?.currency);
  for (const p of data?.drawn?.panels ?? []) {
    add(p.title);
  }

  const cols = data?.columns ?? [];
  const rows = data?.rows ?? [];
  const ccyColIndices = cols
    .map((c, idx) => ({ c, idx }))
    .filter(({ c }) => /(?:^|_)(?:currency|currency_code|ccy)$/i.test(c))
    .map(({ idx }) => idx);

  for (const r of rows.slice(0, 40)) {
    for (const idx of ccyColIndices) {
      add(r[idx]);
    }
  }

  // Check if rows contain an explicit FX rate column so we never use fallback when live FX exists
  let liveFx: number | null = null;
  let fxSourceLabel = `Ref FX 1 USD = ${DEFAULT_REFERENCE_USD_TO_CAD.toFixed(2)} CAD`;
  const fxColIdx = cols.findIndex((c) => /(?:^|_)(?:fx_rate|exchange_rate|cad_usd|usd_cad)$/i.test(c));
  if (fxColIdx >= 0) {
    for (const r of rows) {
      const n = Number(String(r[fxColIdx] ?? "").trim());
      if (Number.isFinite(n) && n > 0.5 && n < 2.5) {
        liveFx = n;
        fxSourceLabel = `ERP FX 1 USD = ${n.toFixed(4)} CAD`;
        break;
      }
    }
  }

  const unit = (item.measure as { unit?: string } | null | undefined)?.unit ?? "";
  const hasMoneyCol = cols.some((c) => !NON_MONEY_SUFFIX_RE.test(c) && MONETARY_COL_RE.test(c));
  const titleLooksMonetary = /\b(revenue|spend|receivable|payable|invoice|margin|profit|sales|balance|cost|ar|ap)\b/i.test(
    `${item.title} ${item.about ?? ""} ${unit}`,
  );
  const isMonetary = found.length > 0 || /money|currency|cad|usd/i.test(unit) || (hasMoneyCol && titleLooksMonetary);

  const sources = extractSqlSources(data?.sql, data?.work?.views);
  const erpBasis = detectErpBasis(sources, data?.sql);

  return {
    primary: found[0] ?? null,
    currencies: found,
    isMonetary,
    erpBasis,
    fxRateUsdToCad: liveFx ?? DEFAULT_REFERENCE_USD_TO_CAD,
    fxSourceLabel,
  };
}

/** Pure: compute a Dual CAD/USD display conversion with explicit FX rate attribution. */
export function computeDualCurrencyDisplay(
  amount: number | null | undefined,
  currency: string | null | undefined,
  opts?: { fxRateUsdToCad?: number; fxSourceLabel?: string; erpBasis?: string | null; compact?: boolean },
): DualCurrencyConversion | null {
  if (amount === null || amount === undefined || !Number.isFinite(amount)) return null;
  const code = String(currency ?? "").trim().toUpperCase();
  if (code !== "CAD" && code !== "USD") return null;

  const rate = opts?.fxRateUsdToCad && opts.fxRateUsdToCad > 0 ? opts.fxRateUsdToCad : DEFAULT_REFERENCE_USD_TO_CAD;
  const counterpartCurrency: "CAD" | "USD" = code === "USD" ? "CAD" : "USD";
  const counterpartAmount = code === "USD" ? amount * rate : amount / rate;
  const fmt = opts?.compact === false ? formatFullMoney : formatCompactMoney;

  return {
    primaryCurrency: code,
    primaryFormatted: fmt(amount, code),
    counterpartCurrency,
    counterpartAmount,
    counterpartFormatted: fmt(counterpartAmount, counterpartCurrency),
    rateLabel: opts?.fxSourceLabel ?? `Ref FX 1 USD = ${rate.toFixed(2)} CAD`,
    erpBasis: opts?.erpBasis ?? null,
  };
}

function formatDateSpan(labels: readonly string[]): string | null {
  const dated = labels
    .map((l) => String(l ?? "").trim())
    .filter((l) => /^\d{4}-\d{2}(?:-\d{2})?$/.test(l) || /^(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{4}$/i.test(l));
  if (dated.length === 0) return null;
  if (dated.length === 1) return dated[0];
  return `${dated[0]} to ${dated[dated.length - 1]}`;
}

/** Pure: derive the full Glass-Box provenance & scope model for any KPI or chart tile. */
export function deriveGlassBoxScope(item: InsightInfo, data?: InsightResult | null, opts?: { advanced?: boolean }): GlassBoxScope {
  const sources = extractSqlSources(data?.sql, data?.work?.views);
  const currency = detectTileCurrency(item, data);

  const definition = item.measure?.definition?.trim();
  const about = (data?.about ?? item.about ?? "").trim();
  const formula =
    definition ||
    about ||
    (opts?.advanced && sources.length > 0
      ? `Computed directly from ${sources.join(", ")} (${item.title}).`
      : `Live calculation for ${item.title}.`);

  const labels = data?.drawn?.labels?.length
    ? data.drawn.labels
    : data?.drawn?.panels?.[0]?.labels ?? [];
  const labelSpan = formatDateSpan(labels);
  const asOf = data?.drawn?.as_of ?? data?.as_of ?? null;
  const dateWindow =
    item.fixed_dates ||
    labelSpan ||
    (asOf ? `Snapshot as of ${formatDate(asOf, { short: true })}` : null);

  const entityScope =
    item.measure?.owner ||
    (item.group ? item.group.replace(/^Measures:\s*/i, "") : "Operations");

  const freshnessParts: string[] = [];
  if (data?.read_at) freshnessParts.push(`refreshed ${ago(data.read_at)}`);
  if (asOf) freshnessParts.push(`as of ${formatDate(asOf, { short: true })}`);
  const rowCount = data?.row_count ?? data?.rows?.length ?? 0;
  const totalRows = data?.total_rows ?? null;
  freshnessParts.push(
    data?.truncated && totalRows
      ? `${rowCount.toLocaleString()} of ${totalRows.toLocaleString()} rows`
      : `${rowCount.toLocaleString()} ${rowCount === 1 ? "row" : "rows"}`,
  );

  const includedRules: string[] = [];
  for (const f of data?.work?.filters ?? []) {
    const label = String(f.text ?? "").trim();
    if (label) includedRules.push(label);
  }
  if (currency.currencies.length > 1) {
    includedRules.push(`Split by currency (${currency.currencies.join(" / ")}) without silent summing`);
  } else if (currency.primary) {
    includedRules.push(`Functional currency: ${currency.primary}${currency.erpBasis ? ` (${currency.erpBasis})` : ""}`);
  }

  const excludedRules: string[] = [];
  for (const x of data?.excluded ?? []) {
    if (x.n === null || x.n === undefined) {
      excludedRules.push(`${x.says}${x.why ? ` (${x.why})` : ""}`);
    } else if (x.n > 0) {
      excludedRules.push(`${x.n.toLocaleString()} ${x.says}`);
    }
  }

  return {
    formula,
    dateWindow,
    entityScope,
    sources,
    freshnessParts,
    includedRules,
    excludedRules,
    currency,
    rowCount,
    totalRows,
    truncated: Boolean(data?.truncated),
  };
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

/** Pure: build a rich 1-click `/ask?q=...` drill-down URL carrying metric name, date window, currency, and active filters. */
export function buildDrillDownAskHref(
  item: InsightInfo,
  data?: InsightResult | null,
  opts?: {
    focusPrompt?: string;
    selectedPoint?: string | null;
    activeFilters?: readonly string[];
    windowFilter?: InlineWindowFilter;
    currencyDisplay?: InlineCurrencyDisplay;
    /** Owner/Team readers: the view names go into the question. */
    advanced?: boolean;
  },
): string {
  const scope = deriveGlassBoxScope(item, data, { advanced: opts?.advanced });
  const contextBits: string[] = [];
  if (opts?.windowFilter && opts.windowFilter !== "all") {
    const opt = INLINE_WINDOW_OPTIONS.find((o) => o.id === opts.windowFilter);
    contextBits.push(`window: ${opt?.label ?? opts.windowFilter}`);
  } else if (scope.dateWindow) {
    contextBits.push(`window: ${scope.dateWindow}`);
  }
  if (opts?.currencyDisplay && opts.currencyDisplay !== "both") {
    contextBits.push(`currency: ${opts.currencyDisplay}`);
  } else if (scope.currency.currencies.length > 0) {
    contextBits.push(`currency: ${scope.currency.currencies.join("/")}`);
  }
  if (opts?.advanced && scope.sources.length > 0) contextBits.push(`views: ${scope.sources.slice(0, 3).join(", ")}`);
  const filters = [...scope.includedRules.filter((r) => !/^Functional currency:|^Split by currency/.test(r)), ...(opts?.activeFilters ?? [])];
  if (filters.length > 0) contextBits.push(`filters: ${filters.slice(0, 3).join("; ")}`);

  const baseQuestion = opts?.focusPrompt?.trim()
    ? opts.focusPrompt.trim()
    : opts?.selectedPoint
      ? `Break down "${item.title}" for ${opts.selectedPoint} and explain what drove it`
      : opts?.windowFilter && opts.windowFilter !== "all" || (opts?.currencyDisplay && opts.currencyDisplay !== "both")
        ? buildInlineFilterPrompt(item, opts?.windowFilter ?? "all", opts?.currencyDisplay ?? "both")
        : `Analyze "${item.title}": explain the top drivers and underlying records`;

  const fullQuery = contextBits.length > 0 ? `${baseQuestion} (${contextBits.join(" | ")})` : baseQuestion;
  return `/ask?q=${encodeURIComponent(fullQuery)}`;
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
 * Compact Dual CAD/USD currency badge with explicit ERP basis and FX rate attribution.
 * Never mixes currencies silently; displays functional currency + reference counterpart.
 */
export function DualCurrencyBadge({
  amount,
  currency,
  fxRateUsdToCad,
  fxSourceLabel,
  erpBasis,
  compact = true,
  testId,
}: {
  amount?: number | null;
  currency?: string | null;
  fxRateUsdToCad?: number;
  fxSourceLabel?: string;
  erpBasis?: string | null;
  compact?: boolean;
  testId?: string;
}) {
  const conv = useMemo(
    () => computeDualCurrencyDisplay(amount, currency, { fxRateUsdToCad, fxSourceLabel, erpBasis, compact }),
    [amount, currency, fxRateUsdToCad, fxSourceLabel, erpBasis, compact],
  );
  if (!conv) return null;

  return (
    <span
      data-testid={testId ?? "dual-currency-badge"}
      title={`${conv.primaryFormatted} (${conv.erpBasis ?? "Functional currency"}) · ${conv.counterpartFormatted} at ${conv.rateLabel}`}
      className="inline-flex flex-wrap items-center gap-1 rounded-md border border-border bg-surface px-1.5 py-0.5 text-[11px] font-medium text-muted tabular-nums"
    >
      <DollarSign className="size-3 shrink-0 text-accent" strokeWidth={2} aria-hidden />
      <span className="text-fg">{conv.primaryCurrency}</span>
      <span className="text-faint" aria-hidden>
        /
      </span>
      <span>~{conv.counterpartFormatted}</span>
      <span className="text-[10px] text-faint">({conv.rateLabel})</span>
    </span>
  );
}

/**
 * Glass-Box Empty / Sparse Chart Notice: explains *why* 0 rows rendered instead of showing a blank canvas.
 */
export function EmptyChartNotice({
  item,
  data,
  filtered,
  onResetFilters,
  onInspectQuery,
  advanced = false,
}: {
  advanced?: boolean;
  item: InsightInfo;
  data: InsightResult;
  filtered?: boolean;
  onResetFilters?: () => void;
  onInspectQuery?: () => void;
}) {
  const scope = useMemo(() => deriveGlassBoxScope(item, data, { advanced }), [item, data, advanced]);
  const reason = filtered
    ? "0 rows matched this filter."
    : scope.dateWindow
      ? `0 rows returned for ${scope.dateWindow}.`
      : "0 rows returned for this view right now.";

  return (
    <div
      data-testid={`empty-chart-notice-${item.id}`}
      className="flex min-h-[124px] flex-col items-center justify-center gap-2 rounded-lg border border-dashed border-border bg-surface/40 px-4 py-5 text-center"
    >
      <p className="text-[13px] font-medium text-fg">{reason}</p>
      <p className="max-w-md text-[12px] text-muted">
        {advanced && scope.sources.length > 0
          ? `Checked ${scope.sources.join(", ")}.`
          : "No matching records were visible in the active scope."}
        {scope.excludedRules.length > 0 ? ` Excluded: ${scope.excludedRules[0]}.` : ""}
      </p>
      <div className="flex flex-wrap items-center justify-center gap-2 pt-0.5">
        {filtered && onResetFilters && (
          <button
            type="button"
            onClick={onResetFilters}
            data-testid={`empty-reset-filters-${item.id}`}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
          >
            <RotateCw className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            Reset filters
          </button>
        )}
        {onInspectQuery && (
          <button
            type="button"
            onClick={onInspectQuery}
            data-testid={`empty-inspect-query-${item.id}`}
            className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-muted hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
          >
            <Code2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            Inspect query
          </button>
        )}
      </div>
    </div>
  );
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
}: {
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
  const inspectReport = useMemo(() => deriveInspectChecks(item, data), [item, data]);
  // Source table names are the builder's view: others see only how fresh the read is.
  const inspectDetail = (chk: InspectCheckItem) =>
    !advanced && chk.id === "lineage_freshness"
      ? (chk.detail.split(" · ").slice(1).join(" · ") || (chk.status === "verified" ? "Read just now" : "Refresh time missing"))
      : chk.detail;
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
      {/* Header + Trust Tier Badge + 1-Click Ask / Drill Down CTA */}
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
              trustTier.kind === "verified_measure"
                ? "border-ok/35 bg-ok/10 text-ok"
                : "border-border bg-bg text-muted",
            )}
          >
            {trustTier.kind === "verified_measure" ? (
              <ShieldCheck className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
            ) : (
              <Code2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            )}
            <span>{trustTier.badgeText}</span>
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          {onRefresh && (
            <button
              type="button"
              onClick={onRefresh}
              disabled={refreshing}
              className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-muted hover:border-border-strong hover:text-fg disabled:opacity-50 cursor-pointer"
            >
              <RotateCw className={cn("size-3 shrink-0", refreshing && "animate-spin")} strokeWidth={2} aria-hidden />
              Refresh
            </button>
          )}
          <Link
            prefetch={false}
            href={drillHref}
            onClick={() => portTileToAsk(hasInlineEdits ? inlinePrompt : undefined)}
            data-testid={`glass-box-drill-ask-${item.id}`}
            className="inline-flex h-6 items-center gap-1 rounded-md bg-fg px-2.5 text-[11.5px] font-medium text-bg transition-opacity hover:opacity-90"
          >
            <Sparkles className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            <span>Ask / Drill Down on this</span>
            <ArrowUpRight className="size-3 shrink-0" strokeWidth={2} aria-hidden />
          </Link>
        </div>
      </div>

      {/* 0. Databricks-Style Inspect SQL Self-Verification Strip */}
      <div
        data-testid={`glass-box-inspect-${item.id}`}
        data-inspect-status={inspectReport.overall}
        className="space-y-1.5 rounded-md border border-border/80 bg-bg/85 px-2.5 py-2 text-[11.5px]"
      >
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span className="inline-flex items-center gap-1.5 font-medium text-fg">
            {inspectReport.overall === "verified" ? (
              <CheckCircle2 className="size-3.5 shrink-0 text-ok" strokeWidth={2.1} aria-hidden />
            ) : (
              <AlertTriangle className="size-3.5 shrink-0 text-warn" strokeWidth={2.1} aria-hidden />
            )}
            <span>{advanced ? "Inspect SQL verification" : "Self-check of this number"}</span>
          </span>
          <span
            data-testid={`glass-box-inspect-badge-${item.id}`}
            className={cn(
              "inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10.5px] font-semibold tabular-nums",
              inspectReport.overall === "verified"
                ? "border-ok/35 bg-ok/10 text-ok"
                : "border-warn/40 bg-warn-soft text-warn",
            )}
          >
            {inspectReport.overall === "verified" ? "Passed" : "Check"} · {inspectReport.passedCount}/{inspectReport.totalCount}
          </span>
        </div>
        <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
          {inspectReport.checks.map((chk) => (
            <div
              key={chk.id}
              data-testid={`glass-box-inspect-check-${item.id}-${chk.id}`}
              data-check-status={chk.status}
              className="flex items-start justify-between gap-2 rounded border border-border/70 bg-surface/50 px-2 py-1"
            >
              <div className="min-w-0 flex-1">
                <span className="block text-[10.5px] font-medium text-faint">{chk.label}</span>
                <span className="block truncate text-[11px] text-fg tabular-nums" title={inspectDetail(chk)}>
                  {inspectDetail(chk)}
                </span>
              </div>
              <span
                className={cn(
                  "mt-0.5 shrink-0 rounded border px-1.5 py-0.5 text-[10px] font-semibold",
                  chk.status === "verified"
                    ? "border-ok/35 bg-ok/10 text-ok"
                    : "border-warn/40 bg-warn-soft text-warn",
                )}
              >
                {chk.status === "verified" ? "Passed" : "Check"}
              </span>
            </div>
          ))}
        </div>
      </div>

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
              {(filtered || hasInlineEdits) && (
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

        {(scope.includedRules.length > 0 || scope.excludedRules.length > 0) && (
          <div className="flex flex-wrap gap-x-4 gap-y-1 text-[11.5px] text-muted">
            {scope.includedRules.length > 0 && (
              <span className="inline-flex items-center gap-1">
                <Filter className="size-3 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                <span>Included: {scope.includedRules.join(" · ")}</span>
              </span>
            )}
            {scope.excludedRules.length > 0 && (
              <span data-testid={`glass-box-excluded-${item.id}`}>
                Excluded: {scope.excludedRules.join(" · ")}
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
