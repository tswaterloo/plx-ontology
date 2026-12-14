"use client";

import Link from "next/link";
import * as React from "react";
import { useW } from "@/app/(w)/shell";
import { DISPLAY_FORMATS, type AskDisplayFormatId } from "@/lib/ask-commands";
import { cn } from "@/lib/cn";
import {
  ArrowDown,
  ArrowUp,
  ArrowUpRight,
  Check,
  ChevronDown,
  ChevronUp,
  Copy,
  Download,
  ExternalLink,
  Search,
  Table2,
  X,
} from "@/lib/icons";
import type { Answer, EvidenceItem, ObjectRef, Source } from "@/lib/types";
import { plural, safeHref, scrubProgressUuids, typeLabel } from "@/lib/format";
import { splitTables } from "@/lib/markdown";
import {
  RecordCell,
  cellText,
  colLabel,
  formatCellValue,
  isExplicitMetricColumn,
  isHiddenColumn,
  isIdColumn,
  isMonthStartColumn,
  isNonMetricColumn,
  isRecordNumber,
  openRecordByNumber,
  isUnmatched,
  useUnmatchedVersion,
  stripFocusPrefix,
} from "./answer-format";
import { isLookupMetadataTable } from "./ask-answer-helpers";
import { conditionsClause, displayNames, sentence } from "@/lib/plain-working";
import { EvidenceDrawer, SourceChip } from "./source-chip";
import {
  cleanEvidenceExcerpt,
  cleanEvidenceTitle,
  deduplicateEvidence,
  EvidenceList,
  groupLabelFor,
  resolveInternalRecordTarget,
} from "./evidence-list";
import { cleanSenderName } from "./comms/clean-message";
import { exactRecordHref, extractRecordIdentity } from "./source-view-helpers";
import { AnswerStateCards } from "./answer-state-cards";
import { ChartView, type AskChart, type ChartReference } from "./charts/chart-view";
import { chartToTable, fileName, toCsv } from "./charts/export";
import { openHref as openInTab } from "@/lib/api-links";
import { useLater } from "@/lib/use-later";

export { isLookupMetadataTable };

export interface AskDisplaySwitcherProps {
  answer?: Answer;
  title?: string;
  columns?: string[];
  rows?: (string | number | null)[][];
  defaultView?: AskDisplayFormatId;
  view?: AskDisplayFormatId;
  onViewChange?: (view: AskDisplayFormatId) => void;
  /** Optional custom Brief panel node rendered when activeView === "brief" (e.g. native Ask answer body). */
  briefContent?: React.ReactNode;
  /** Hide duplicate Copy MD/CSV export controls while activeView === "brief" inside an existing footer card. */
  hideBriefExportActions?: boolean;
  /** Steps executed on this turn (keeps Evidence tab available on follow-up turns with 0 direct citations). */
  turnSteps?: string[];
  /** Deduplicated sources from earlier turns in the same conversation (shown on follow-up turns). */
  priorEvidence?: EvidenceItem[];
  className?: string;
}

/** The first column of a wide table stays in view while the rest scrolls under it. */
const STICKY_FIRST = "answer-sticky-col sticky left-0 z-[1] pl-0 pr-4 shadow-[inset_-1px_0_0_var(--border)]";

export interface NormalizedTable {
  title: string;
  columns: string[];
  rows: (string | number | null)[][];
  query?: string | null;
  asOf?: string | null;
  citedIndex?: number;
  sourceKind?: "prop" | "markdown" | "cited" | "chart";
  /** The read's conditions in plain words (a cited query's ``work.said``). */
  said?: readonly string[] | null;
}

interface TimelineEntry {
  id: string;
  dateRaw: string;
  monthOnly?: boolean;
  sortMs: number;
  title: string;
  detail: string;
  source?: string;
  openUrl?: string | null;
  handle?: string | null;
  external?: boolean;
  recordRef?: { value: string; kind: string } | null;
}

interface FlatWorkItem {
  id: string;
  groupTitle: string;
  source?: string | null;
  who?: string | null;
  when?: string | null;
  text: string;
  openUrl?: string | null;
}

const ISO_DATE_RE = /\b(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)\b/;
const MONTH_YEAR_RE = /\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}\b/i;
const DATE_COL_NAME_RE =
  /(?:^|[\s_-])(?:date|due|eta|at|time|created|updated|promised|expected|month|period)(?:$|[\s_-])/i;
const INITIAL_CARDS = 24;

export type SwitcherChartKind =
  | "bar"
  | "hbar"
  | "area"
  | "line"
  | "stacked_bar"
  | "grouped_bar"
  | "donut"
  | "pie"
  | "waterfall"
  | "scatter";

const CHART_KIND_OPTIONS: readonly { id: SwitcherChartKind; label: string }[] = [
  { id: "bar", label: "Bar" },
  { id: "hbar", label: "Horizontal bar" },
  { id: "line", label: "Line" },
  { id: "area", label: "Area" },
  { id: "grouped_bar", label: "Grouped bar" },
  { id: "stacked_bar", label: "Stacked bar" },
  { id: "donut", label: "Donut" },
  { id: "pie", label: "Pie" },
  { id: "waterfall", label: "Waterfall" },
  { id: "scatter", label: "Scatter" },
];

const CHART_KIND_LABEL: Record<SwitcherChartKind, string> = Object.fromEntries(
  CHART_KIND_OPTIONS.map((o) => [o.id, o.label]),
) as Record<SwitcherChartKind, string>;

const PROMPT_LIKE_RE =
  /^(?:can\s+you|could\s+you|would\s+you|please\s+|pull\s+all\b|find\s+(?:all|me)\b|show\s+me\b|list\s+all\b|tell\s+me\b|give\s+me\b|what\s+(?:are|were|is)\b|which\s+|how\s+(?:many|much|did)\b|who\s+|why\s+|compare\s+)/i;

function isPromptLikeTitle(raw: string): boolean {
  const s = raw.trim();
  if (!s) return true;
  if (s.endsWith("?")) return true;
  if (s.length > 56) return true;
  return PROMPT_LIKE_RE.test(s);
}

/** Find the nearest markdown heading or standalone bold title right above a markdown table. */
function extractHeadingAboveTable(precedingText: string | undefined): string | null {
  if (!precedingText) return null;
  const lines = precedingText
    .replace(/\r\n?/g, "\n")
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
  const window = lines.slice(-4).reverse();
  for (const line of window) {
    const hm = /^#{1,6}\s+(.+)$/.exec(line);
    if (hm) {
      const clean = stripMarkdownEmphasis(hm[1]).replace(/[:\-–—]+$/, "").trim();
      if (clean && !isPromptLikeTitle(clean)) return clean;
    }
    const bm = /^\*\*([^*\n]{2,64})\*\*:?$/.exec(line);
    if (bm) {
      const clean = bm[1].replace(/[:\-–—]+$/, "").trim();
      if (clean && !isPromptLikeTitle(clean)) return clean;
    }
  }
  return null;
}

function stripHiddenColumns(
  columns: string[],
  rows: (string | number | null)[][],
): { columns: string[]; rows: (string | number | null)[][] } {
  const stringRows = rows.map((r) => r.map((c) => (c == null ? null : String(c))));
  const keepIndices = columns
    .map((col, idx) => (isHiddenColumn(col, stringRows, idx) ? -1 : idx))
    .filter((idx) => idx >= 0);
  if (keepIndices.length === 0 || keepIndices.length === columns.length) {
    return { columns, rows };
  }
  return {
    columns: keepIndices.map((idx) => columns[idx]),
    rows: rows.map((r) => keepIndices.map((idx) => r[idx] ?? null)),
  };
}

function humanizeEvidenceTitle(raw: string): string {
  const scrubbed = scrubProgressUuids(raw || "").trim();
  if (!scrubbed) return "Records read";
  if (/^[a-z0-9_]+$/i.test(scrubbed) && scrubbed.includes("_")) {
    return colLabel(scrubbed);
  }
  // "supplier invoices" (what was read, in words): a label, so sentence case
  const named = scrubbed.split(/,\s*/).map((p) => (/^[a-z0-9_]+$/i.test(p) && p.includes("_") ? colLabel(p) : p)).join(", ");
  return /^[a-z]/.test(named) ? named[0].toUpperCase() + named.slice(1) : named;
}

function stripMarkdownEmphasis(raw: string): string {
  return raw.replace(/\*\*|__|`/g, "").replace(/^\*+|\*+$/g, "").trim();
}

function parseNumeric(raw: string | number | null | undefined): number | null {
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : null;
  if (raw === null || raw === undefined) return null;
  const stripped = stripMarkdownEmphasis(String(raw))
    .replace(/\u2212/g, "-")
    .replace(/\s+(?:CAD|USD|EUR|GBP|AUD|NZD|CHF)$/i, "")
    .replace(/^([+-]?)\s*(?:CA|US|AU|NZ)?[$€£]\s*/, "$1");
  const cleaned = stripped.replace(/[$,€£%\s,]/g, "").trim();
  if (!cleaned || !/^[+-]?\d+(?:\.\d+)?$/.test(cleaned)) return null;
  const n = Number(cleaned);
  return Number.isFinite(n) ? n : null;
}

function parseDateMs(raw: string | number | null | undefined): number | null {
  if (raw === null || raw === undefined) return null;
  const text = String(raw).trim();
  if (!text) return null;
  // ISO, "Oct 28, 2026", and the app's own "28 Oct 2026"
  if (/^\d{4}-\d{2}-\d{2}/.test(text) || MONTH_YEAR_RE.test(text) || /^\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4}$/i.test(text)) {
    const ms = Date.parse(text);
    return Number.isNaN(ms) ? null : ms;
  }
  return null;
}

function compareCells(
  a: string | number | null | undefined,
  b: string | number | null | undefined,
): number {
  const numA = parseNumeric(a);
  const numB = parseNumeric(b);
  if (numA !== null && numB !== null) return numA - numB;

  const dateA = parseDateMs(a);
  const dateB = parseDateMs(b);
  if (dateA !== null && dateB !== null) return dateA - dateB;

  const strA = String(a ?? "").trim();
  const strB = String(b ?? "").trim();
  return strA.localeCompare(strB, undefined, { numeric: true, sensitivity: "base" });
}

/** Extract all user-facing tables in unified precedence order (matching artifactsFromAnswer):
 *  1) explicit prop table, 2) markdown tables written in direct_answer, 3) non-lookup cited tables, 4) chart tables. */
export function extractAllTables(
  answer: Answer | undefined,
  propTitle: string | undefined,
  propCols: string[] | undefined,
  propRows: (string | number | null)[][] | undefined,
): NormalizedTable[] {
  if (propCols && propCols.length > 0 && propRows) {
    const clean = stripHiddenColumns(propCols, propRows);
    return [
      {
        title: propTitle || "Results",
        columns: clean.columns,
        rows: clean.rows,
        sourceKind: "prop",
      },
    ];
  }

  const out: NormalizedTable[] = [];

  // 1. Written Markdown tables in direct_answer first (matches artifactsFromAnswer & 12-01 walk).
  // Derive each table's title from the nearest markdown heading above it (or "Answer table") — never raw user prompts.
  const segments = answer?.direct_answer ? splitTables(answer.direct_answer) : [];
  let mdCount = 0;
  for (let si = 0; si < segments.length; si++) {
    const seg = segments[si];
    if (seg.kind !== "table" || seg.head.length === 0 || seg.rows.length === 0) continue;
    mdCount += 1;
    const prevText = si > 0 && segments[si - 1]?.kind === "text" ? (segments[si - 1] as { kind: "text"; text: string }).text : undefined;
    const heading = extractHeadingAboveTable(prevText);
    const clean = stripHiddenColumns(seg.head, seg.rows);
    out.push({
      title: heading || (mdCount === 1 ? "Answer table" : `Answer table ${mdCount}`),
      columns: clean.columns,
      rows: clean.rows,
      sourceKind: "markdown",
    });
  }

  // 2. Every non-lookup cited query table (preserving citedIndex so Evidence "Inspect rows" selects the exact query).
  const citedList = answer?.cited ?? [];
  citedList.forEach((cited, idx) => {
    if (
      (cited.columns?.length ?? 0) === 0 ||
      (cited.rows?.length ?? 0) === 0 ||
      isLookupMetadataTable(cited.columns, cited.about)
    ) {
      return;
    }
    const clean = stripHiddenColumns(cited.columns, cited.rows);
    const label = humanizeEvidenceTitle(cited.about || "");
    const safeProp = propTitle && !isPromptLikeTitle(propTitle) ? propTitle : null;
    out.push({
      title: label || safeProp || `Table ${out.length + 1}`,
      columns: clean.columns,
      rows: clean.rows,
      query: cited.query,
      asOf: cited.as_of,
      citedIndex: idx,
      sourceKind: "cited",
      said: cited.work?.said ?? null,
    });
  });

  // 3. Chart-derived tables when no markdown/cited tables exist.
  if (out.length === 0 && answer?.charts && answer.charts.length > 0) {
    answer.charts.forEach((ch, idx) => {
      const converted = chartToTable(ch);
      if (converted.columns.length > 0 && converted.rows.length > 0) {
        const clean = stripHiddenColumns(converted.columns, converted.rows);
        out.push({
          title: idx === 0 ? (propTitle || ch.title || "Results") : (ch.title || `Chart ${idx + 1}`),
          columns: clean.columns,
          rows: clean.rows,
          query: ch.sql,
          asOf: ch.as_of,
          sourceKind: "chart",
        });
      }
    });
  }

  return out;
}

export function extractTable(
  answer: Answer | undefined,
  propTitle: string | undefined,
  propCols: string[] | undefined,
  propRows: (string | number | null)[][] | undefined,
): NormalizedTable | null {
  return extractAllTables(answer, propTitle, propCols, propRows)[0] ?? null;
}

function getChartableNumericColumns(table: NormalizedTable | null): number[] {
  if (!table || table.columns.length < 2 || table.rows.length === 0) return [];
  const numericIndices: number[] = [];
  for (let c = 0; c < table.columns.length; c++) {
    const col = table.columns[c];
    if (isIdColumn(col) || isNonMetricColumn(col)) continue;
    const hasNum = table.rows.some((r) => parseNumeric(r[c]) !== null);
    if (hasNum) numericIndices.push(c);
  }
  return numericIndices;
}

const KEY_CARD_METRIC_RE = /(?:days?_?late|overdue|total|amount|value|revenue|margin|balance|qty|quantity|count|price|cost|rate|open)/i;

function selectCardColumns(table: NormalizedTable): number[] {
  const rest = table.columns.map((_, idx) => idx).slice(1);
  if (rest.length <= 6) return rest;
  const numericSet = new Set(getChartableNumericColumns(table));
  const metricCols = rest.filter((ci) => numericSet.has(ci) || KEY_CARD_METRIC_RE.test(table.columns[ci]));
  const otherCols = rest.filter((ci) => !metricCols.includes(ci));
  // Keep up to 4 descriptive columns + ensure key numeric metrics (e.g. Days late, Total) are always included (up to 6 total).
  const keepMetrics = metricCols.slice(0, 3);
  const keepOthers = otherCols.slice(0, Math.max(2, 6 - keepMetrics.length));
  return [...new Set([...keepOthers, ...keepMetrics])].sort((a, b) => a - b).slice(0, 6);
}

/** True when a column only numbers the rows (1, 2, 3 ... in row order, or back down): an ordinal says
 *  where a row sits, not how much of anything it holds, so it is never the default figure to plot. */
export function isRowOrdinal(table: NormalizedTable, col: number): boolean {
  const vals = table.rows.map((r) => parseNumeric(r[col]));
  if (vals.length < 2 || vals.some((v) => v == null)) return false;
  const n = vals.length;
  const up = vals.every((v, i) => v === i + 1);
  const down = vals.every((v, i) => v === n - i);
  // ranks restarting per group (1..5, 1..5) number rows too
  const restarts = vals.every((v, i) => (v === 1 ? true : v === (vals[i - 1] ?? 0) + 1));
  return up || down || (restarts && vals[0] === 1 && Math.max(...(vals as number[])) > 1);
}

/** The figure a chart of these rows shows by default: explicit money/amount/count/qty/days metrics
 *  strictly ahead of uncategorized numeric columns, and never a row ordinal. */
export function defaultMetricColumn(table: NormalizedTable, numericIndices: number[]): number {
  const nonOrdinal = numericIndices.filter((c) => !isRowOrdinal(table, c));
  const explicit = nonOrdinal.find((c) => isExplicitMetricColumn(table.columns[c]));
  return explicit ?? nonOrdinal[0] ?? numericIndices[0];
}

const CHART_TITLE_MAX_LEN = 72;

function capTitleAtWordBoundary(text: string, maxLen: number): string {
  const clean = text.replace(/\s+/g, " ").trim();
  if (clean.length <= maxLen) return clean;
  const slice = clean.slice(0, maxLen - 1);
  const lastSpace = slice.lastIndexOf(" ");
  const cut = lastSpace >= Math.floor(maxLen * 0.55) ? slice.slice(0, lastSpace) : slice;
  return `${cut.replace(/[,:;.\-–—\s]+$/, "")}\u2026`;
}

/** Derive a crisp chart heading: keeps short titles intact, replaces verbose prompt paragraphs
 *  with "<Metric> by <Label>" when available, or caps cleanly around ~68-72 chars with ellipsis. */
export function formatChartTitle(
  rawTitle: string | undefined,
  seriesName?: string,
  labelCol?: string,
): string {
  const stripped = stripFocusPrefix(stripMarkdownEmphasis(rawTitle ?? "")).text.replace(/\s+/g, " ").trim();
  const cleanSeries = seriesName ? stripMarkdownEmphasis(seriesName).trim() : "";
  const cleanLabel = labelCol ? colLabel(stripMarkdownEmphasis(labelCol)).trim() : "";
  const derived = cleanSeries && cleanLabel ? `${cleanSeries} by ${cleanLabel}` : "";
  if (!stripped || /^(?:results|answer table(?:\s+\d+)?|table\s+\d+)$/i.test(stripped)) {
    return capTitleAtWordBoundary(derived || "Chart", CHART_TITLE_MAX_LEN);
  }
  if (stripped.length <= CHART_TITLE_MAX_LEN) {
    return stripped;
  }
  if (derived) {
    return capTitleAtWordBoundary(derived, CHART_TITLE_MAX_LEN);
  }
  return capTitleAtWordBoundary(stripped, CHART_TITLE_MAX_LEN);
}

const TABLE_PICKER_MAX_LEN = 28;

/** Disambiguate duplicate multi-table picker labels, capping each cleanly at max 28 chars and stripping prompt-like text. */
export function disambiguateTableLabels(tables: readonly NormalizedTable[]): string[] {
  const baseLabels = tables.map((t, idx) => {
    const raw = stripFocusPrefix(stripMarkdownEmphasis(t.title || "")).text.replace(/\s+/g, " ").trim();
    // a read over several record kinds ("Batches, customers, products, ...") is named by its first
    const kinds = raw.split(/,\s*/).filter(Boolean);
    if (t.sourceKind === "cited" && kinds.length > 2 && raw.length > TABLE_PICKER_MAX_LEN) {
      return `${kinds.length} kinds of records`;   // counted: each kind is named on the Evidence tab
    }
    if (!raw || /^results$/i.test(raw) || isPromptLikeTitle(raw)) {
      return t.sourceKind === "markdown"
        ? (idx === 0 ? "Answer table" : `Answer table ${idx + 1}`)
        : `Table ${idx + 1}`;
    }
    return capTitleAtWordBoundary(raw, TABLE_PICKER_MAX_LEN);
  });

  const groups = new Map<string, number[]>();
  baseLabels.forEach((lbl, idx) => {
    const key = lbl.toLowerCase();
    const list = groups.get(key) ?? [];
    list.push(idx);
    groups.set(key, list);
  });

  const result = [...baseLabels];
  for (const indices of groups.values()) {
    if (indices.length <= 1) continue;
    const colSets = indices.map(
      (idx) => new Set(tables[idx].columns.map((c) => colLabel(stripMarkdownEmphasis(c)).toLowerCase()).filter(Boolean)),
    );
    const sharedAcrossAll = new Set(
      [...colSets[0]].filter((c) => colSets.every((set) => set.has(c))),
    );
    const candidates = indices.map((idx) => {
      const distinct = tables[idx].columns
        .map((c) => colLabel(stripMarkdownEmphasis(c)).trim())
        .find((c) => c && !sharedAcrossAll.has(c.toLowerCase()));
      if (!distinct) return null;
      // the business name stays whole; the distinguishing column follows it
      return `${baseLabels[idx]} \u00b7 ${distinct}`;
    });
    const allDistinctAndUnique =
      candidates.every((c): c is string => Boolean(c)) &&
      new Set(candidates.map((c) => c!.toLowerCase())).size === indices.length;

    if (allDistinctAndUnique) {
      indices.forEach((idx, pos) => {
        result[idx] = candidates[pos]!;
      });
    } else {
      // else the first condition of its read that the others do not share ("supplier
      // contains “stork”"); with none, the same business name stands: the row count beside
      // it and the conditions above its rows tell them apart (never "#1", "#2")
      const saids = indices.map((idx) => (tables[idx].said ?? []).filter((x) => !/^a further condition\b/i.test(x)));
      const own = saids.map((list, pos) => list.find((c) => saids.every((other, q) => q === pos || !other.includes(c))) ?? null);
      if (own.every(Boolean) && new Set(own.map((c) => c!.toLowerCase())).size === indices.length) {
        indices.forEach((idx, pos) => {
          // the business name stays whole; the condition is what gets shortened (full on hover)
          const budget = Math.max(24, 52 - baseLabels[idx].length - 3);
          result[idx] = `${baseLabels[idx]} \u00b7 ${capTitleAtWordBoundary(own[pos]!, budget)}`;
        });
      }
    }
  }
  return result;
}

type RowUnitKind = "percent" | "change" | "count" | "primary";

const CHANGE_ROW_LABEL_RE = /\b(?:change|variance|diff(?:erence)?|yoy|mom|delta|growth)\b/i;
const COUNT_ROW_LABEL_RE = /\b(?:invoices?|orders?|counts?|rows?|items?|lines?|pos?)\b/i;
const RECORD_ID_LABEL_RE = /^(?:po|so|inv|invoice|order|item|line)[\s#-]*\d/i;
const MONETARY_COL_RE = /(?:^|[\s_(])(?:cad|usd|eur|gbp|sales|revenue|amount|spend|cost|value|price|balance|owed|subtotal|invoiced|margin)(?:$|[\s_)])/i;

function classifyRowUnitKinds(
  labels: string[],
  rawCells: (string | number | null | undefined)[],
  values: (number | null)[],
  metricColumn: string,
): RowUnitKind[] {
  const preliminary: ("percent" | "change" | "count_candidate" | "primary")[] = labels.map((label, i) => {
    const rawStr = rawCells[i] == null ? "" : stripMarkdownEmphasis(String(rawCells[i]));
    if (rawStr.includes("%")) return "percent";
    if (CHANGE_ROW_LABEL_RE.test(label)) return "change";
    if (!RECORD_ID_LABEL_RE.test(label) && COUNT_ROW_LABEL_RE.test(label) && !/[$€£]/.test(rawStr)) {
      return "count_candidate";
    }
    return "primary";
  });

  const primaryIndices = preliminary
    .map((k, i) => (k === "primary" && values[i] != null ? i : -1))
    .filter((i) => i >= 0);

  const colIsMonetary = MONETARY_COL_RE.test(stripMarkdownEmphasis(metricColumn));
  const primaryHasCurrencyOrDecimal = primaryIndices.some((i) => {
    const s = rawCells[i] == null ? "" : stripMarkdownEmphasis(String(rawCells[i]));
    return /[$€£]|\b(?:CAD|USD|EUR|GBP)\b/i.test(s) || /\.\d+/.test(s);
  });
  const maxPrimaryAbs = primaryIndices.reduce(
    (max, i) => Math.max(max, Math.abs(values[i] ?? 0)),
    0,
  );

  return preliminary.map((kind, i) => {
    if (kind !== "count_candidate") return kind;
    if (primaryIndices.length === 0) return "primary";
    const val = values[i];
    const rawStr = rawCells[i] == null ? "" : stripMarkdownEmphasis(String(rawCells[i]));
    const isWholeNumber = val != null && Number.isInteger(val) && !/\.\d+/.test(rawStr);
    const muchSmallerThanPrimary = val != null && maxPrimaryAbs >= 1000 && Math.abs(val) < maxPrimaryAbs * 0.1;
    if (colIsMonetary || (primaryHasCurrencyOrDecimal && isWholeNumber) || muchSmallerThanPrimary) {
      return "count";
    }
    return "primary";
  });
}

const SHARE_COL_RE = /\b(?:share|mix|split|proportion|breakdown|pct|percent|percentage)\b/i;
const VARIANCE_COL_RE = /\b(?:change|variance|delta|diff(?:erence)?|bridge|net\s+change|movement)\b/i;

export function pickLabelColumnIndex(
  table: NormalizedTable,
  numericIndices: number[],
): number {
  const textCols = table.columns.map((_, i) => i).filter((i) => !numericIndices.includes(i));
  // name the bars by a column with one value per row (a customer), not one that repeats (a currency)
  const distinct = (i: number) =>
    new Set(table.rows.map((r) => stripMarkdownEmphasis(String(r[i] ?? "")).toLowerCase())).size === table.rows.length;
  // and by a name before a code (12-01: bars read "NIUB01" where the rows also held "Three Ships")
  const codeHead = (i: number) =>
    isIdColumn(table.columns[i]) ||
    isNonMetricColumn(table.columns[i]) ||
    /\b(?:code|id|no\.?|number|#)$/i.test(colLabel(table.columns[i]).trim());
  const labelIdx =
    textCols.find((i) => distinct(i) && !codeHead(i)) ??
    textCols.find(distinct) ??
    textCols[0] ??
    -1;
  return labelIdx === -1 ? 0 : labelIdx;
}

export function pickDefaultChartKind(
  table: NormalizedTable | null,
  metricColIndex?: number | null,
): SwitcherChartKind {
  if (!table || table.columns.length < 2 || table.rows.length < 2) return "bar";
  const numericIndices = getChartableNumericColumns(table);
  if (numericIndices.length === 0) return "bar";
  const labelIdx = pickLabelColumnIndex(table, numericIndices);
  const chosenIdx =
    metricColIndex != null && numericIndices.includes(metricColIndex)
      ? metricColIndex
      : defaultMetricColumn(table, numericIndices);

  const sliced = table.rows.slice(0, 20);
  const labels = sliced.map((r) => stripMarkdownEmphasis(String(r[labelIdx] ?? "")).trim());
  const vals = sliced
    .map((r) => parseNumeric(r[chosenIdx]))
    .filter((v): v is number => v !== null && Number.isFinite(v));
  const colName = stripMarkdownEmphasis(table.columns[chosenIdx] ?? "");
  const labelColName = stripMarkdownEmphasis(table.columns[labelIdx] ?? "");

  // Time series -> Area (non-negative with >= 4 points) or Line
  const dateHits = labels.filter((l) => parseDateMs(l) !== null).length;
  const isTimeSeries =
    (DATE_COL_NAME_RE.test(labelColName) && dateHits >= Math.max(2, Math.floor(labels.length * 0.6))) ||
    (labels.length >= 3 && dateHits >= Math.ceil(labels.length * 0.75));
  if (isTimeSeries) {
    const allNonNeg = vals.length > 0 && vals.every((v) => v >= 0);
    return allNonNeg && vals.length >= 4 ? "area" : "line";
  }

  // Variance / bridge with both positive and negative values -> Waterfall
  const hasPos = vals.some((v) => v > 0);
  const hasNeg = vals.some((v) => v < 0);
  if (hasPos && hasNeg && (VARIANCE_COL_RE.test(colName) || VARIANCE_COL_RE.test(table.title))) {
    return "waterfall";
  }

  // Share / mix across small category count -> Donut
  if (
    labels.length >= 2 &&
    labels.length <= 6 &&
    vals.length === labels.length &&
    vals.every((v) => v > 0) &&
    SHARE_COL_RE.test(colName)
  ) {
    return "donut";
  }

  // Long category labels or > 6 categories -> Horizontal bar
  const avgLen = labels.reduce((sum, l) => sum + l.length, 0) / Math.max(1, labels.length);
  const maxLen = Math.max(0, ...labels.map((l) => l.length));
  if (labels.length > 6 || avgLen > 14 || maxLen > 20) {
    return "hbar";
  }

  return "bar";
}

/** Each row is one record (an invoice, an order): some identifier column holds a different
 * number on every row. Such rows are listed, not charted. */
export function rowsAreRecords(table: NormalizedTable): boolean {
  if (table.rows.length < 2) return false;
  return table.columns.some((col, ci) => {
    if (!isIdColumn(colLabel(stripMarkdownEmphasis(col))) && !isIdColumn(col)) return false;
    const vals = table.rows.map((r) => (r[ci] == null ? "" : String(r[ci]).trim()));
    return vals.every(Boolean) && new Set(vals).size === vals.length;
  });
}

const NUM_TEXT = String.raw`\d[\d,]*(?:\.\d+)?`;
const toNum = (t: string) => Number(t.replace(/,/g, ""));

/** The answer's headline: its first paragraph, as written (the finding it leads with). */
export function headlineOf(answer: Answer | undefined): string {
  const text = (answer?.direct_answer ?? "").replace(/\*\*|__/g, "");
  return (text.split(/\n\s*\n/)[0] ?? "").trim();
}

/** A reading's unit as its column states it after the last comma ("Viscosity (24 h), cps"). */
function unitOf(label: string): string | null {
  const m = /,\s*([A-Za-z%°/]+)\s*$/.exec(label.trim());
  return m ? m[1] : null;
}

/** The words a column is named by (letters only, 3 or more): matched against the headline. */
function nameWords(label: string): string[] {
  return (label.toLowerCase().match(/[a-z]{3,}/g) ?? []).filter((w) => w !== unitOf(label)?.toLowerCase());
}

export interface Readings {
  chart: AskChart;
  /** the table column it plots */
  metric: number;
  reference: ChartReference | null;
  finding: string | null;
}

/** Readings over time from rows that are records (one batch, one test): the metric the
 * headline is about (its column named in the headline; else the first non-money one) as
 * dots on a line by date. A limit the headline states in the column's own unit is drawn,
 * and when a column of the table names a range that limit belongs to ("Vs. 2,500–8,000"),
 * that range is the band and each reading outside it is marked. Nothing is read from a
 * product or a keyword: only the answer's own figures, columns and units. Null when the
 * rows have no date or no such metric. */
export function readingsChart(table: NormalizedTable | null, answer: Answer | undefined, picked?: number | null): Readings | null {
  if (!table || table.rows.length < 2 || !rowsAreRecords(table)) return null;
  const dateIdx = table.columns.findIndex((c, ci) =>
    !isIdColumn(c) && table.rows.filter((r) => parseDateMs(r[ci]) !== null).length >= Math.max(2, table.rows.length - 1));
  if (dateIdx < 0) return null;
  const metrics = getChartableNumericColumns(table).filter((ci) => ci !== dateIdx && !MONETARY_COL_RE.test(table.columns[ci]) && !isIdColumn(table.columns[ci]));
  if (metrics.length === 0) return null;
  const head = headlineOf(answer).toLowerCase();
  const named = metrics.find((ci) => nameWords(table.columns[ci]).some((w) => head.includes(w)));
  const mi = picked != null && metrics.includes(picked) ? picked : named ?? metrics[0];
  const label = stripMarkdownEmphasis(table.columns[mi]);
  const rows = table.rows
    .map((r) => ({ ms: parseDateMs(r[dateIdx]), raw: r[dateIdx], v: parseNumeric(r[mi]) }))
    .filter((p): p is { ms: number; raw: string | number | null; v: number | null } => p.ms !== null)
    .sort((a, b) => a.ms - b.ms);
  const values = rows.map((p) => p.v);
  const known = values.filter((v): v is number => v !== null);
  if (known.length < 2) return null;
  const chart: AskChart = {
    kind: "line",
    title: `${label} by ${colLabel(stripMarkdownEmphasis(table.columns[dateIdx])).toLowerCase()}`,
    x: table.columns[dateIdx],
    labels: rows.map((p) => stripMarkdownEmphasis(formatCellValue(p.raw, "date"))),
    series: [{ name: label, values }],
    as_of: table.asOf ?? null,
    sql: table.query ?? null,
    rows: table.rows.length,
    shown: rows.length,
  } as AskChart;
  // a limit the headline states in this reading's unit, within the readings' own scale
  const unit = unitOf(label);
  const lo = Math.min(...known), hi = Math.max(...known);
  let reference: ChartReference | null = null;
  let finding: string | null = null;
  if (unit) {
    const said = new RegExp(`(${NUM_TEXT})\\s*${unit.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}\\b`, "i").exec(headlineOf(answer));
    const limit = said ? toNum(said[1]) : NaN;
    if (Number.isFinite(limit) && limit >= lo / 10 && limit <= hi * 10) {
      reference = { value: limit, label: `${said![1]} ${unit}` };
      for (const c of table.columns) {
        const r = new RegExp(`(${NUM_TEXT})\\s*[\u2013\u2014-]\\s*(${NUM_TEXT})`).exec(c);
        if (r && (toNum(r[1]) === limit || toNum(r[2]) === limit)) {
          reference = { ...reference, low: toNum(r[1]), high: toNum(r[2]) };
          break;
        }
      }
      if (reference.low != null || reference.high != null) {
        const out = known.filter((v) => (reference!.low != null && v < reference!.low) || (reference!.high != null && v > reference!.high)).length;
        finding = `${out} of ${known.length} outside ${(reference.low ?? 0).toLocaleString("en-US")}\u2013${(reference.high ?? 0).toLocaleString("en-US")} ${unit}`;
      }
    }
  }
  return { chart, metric: mi, reference, finding };
}

/** What a single-series bar chart shows at a glance, for its title: the largest bar and its
 * value ("Highest: Customer Service, 21"); null when no one bar stands out. The chart's
 * darker bar is that one, so the title states why it is marked. */
export function chartFinding(chart: AskChart): string | null {
  if (chart.kind !== "bar" || (chart.series?.length ?? 0) !== 1) return null;
  const vals = chart.series![0].values;
  const labels = chart.labels ?? [];
  let best = -1;
  for (let i = 0; i < vals.length; i++) {
    const v = vals[i];
    if (typeof v !== "number" || !Number.isFinite(v)) continue;
    if (best < 0 || Math.abs(v) > Math.abs(vals[best] as number)) best = i;
  }
  if (best < 0 || !labels[best]) return null;
  const others = vals.filter((v, i) => i !== best && typeof v === "number");
  if (others.length === 0 || others.every((v) => Math.abs(v as number) === Math.abs(vals[best] as number))) return null;
  const v = vals[best] as number;
  const shown = Number.isInteger(v) ? v.toLocaleString("en-US") : v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  return `Highest: ${labels[best]}, ${shown}${chart.currency ? ` ${chart.currency}` : ""}`;
}

export function deriveChart(
  table: NormalizedTable | null,
  kind: SwitcherChartKind | "auto" = "auto",
  metricColIndex?: number | null,
): AskChart | null {
  if (!table || table.columns.length < 2 || table.rows.length < 2) return null;
  if (isLookupMetadataTable(table.columns, table.title)) return null;
  const numericIndices = getChartableNumericColumns(table);
  if (numericIndices.length === 0) return null;
  const labelIdx = pickLabelColumnIndex(table, numericIndices);

  // Plot one chosen numeric metric so incompatible Y-axis scales (e.g. Days late vs Total $) never share a Y-axis.
  const chosenIdx =
    metricColIndex != null && numericIndices.includes(metricColIndex)
      ? metricColIndex
      : defaultMetricColumn(table, numericIndices);
  const resolvedKind: SwitcherChartKind =
    kind === "auto" ? pickDefaultChartKind(table, chosenIdx) : kind;
  const sliced = table.rows.slice(0, 20);
  // an empty label is said as what it is ("No department"), never "Row 1"
  const noLabel = `No ${colLabel(stripMarkdownEmphasis(table.columns[labelIdx])).toLowerCase()}`;
  const rawLabels = sliced.map((r) => {
    const clean = r[labelIdx] == null ? "" : stripMarkdownEmphasis(String(r[labelIdx])).trim();
    return String(cellText(clean || noLabel) || noLabel);
  });
  const rawCells = sliced.map((r) => r[chosenIdx]);
  const rawValues = rawCells.map((cell) => parseNumeric(cell));

  // Filter out incompatible summary/metadata rows (e.g. "Change from Oct 2026: +29.0%",
  // "Invoices, Nov 2026: 278") when a table mixes them with primary magnitude rows.
  const unitKinds = classifyRowUnitKinds(rawLabels, rawCells, rawValues, table.columns[chosenIdx]);
  const primaryCount = unitKinds.filter((k, i) => k === "primary" && rawValues[i] != null).length;
  const hasMetadataRows = unitKinds.some((k) => k !== "primary");

  let keptRowIndices: number[] = rawLabels.map((_, i) => i);
  let filteredSummary = false;
  if (hasMetadataRows && primaryCount >= 2) {
    keptRowIndices = [];
    for (let i = 0; i < rawLabels.length; i++) {
      if (unitKinds[i] === "primary" && rawValues[i] != null) {
        keptRowIndices.push(i);
      }
    }
    filteredSummary = true;
  } else if (hasMetadataRows && primaryCount > 0) {
    return null;
  }

  const filteredLabels = keptRowIndices.map((i) => rawLabels[i]);
  const filteredValues = keptRowIndices.map((i) => rawValues[i]);
  const keptRows = keptRowIndices.map((i) => sliced[i]);

  // Normalize duplicate-case category labels (e.g. "ACTIVE" + "Active") by combining case-only duplicates.
  const exactSet = new Set(filteredLabels);
  const lowerSet = new Set(filteredLabels.map((l) => l.toLowerCase()));
  let labels = filteredLabels;
  let values: (number | null)[] = filteredValues;
  const canMergeMultiSeries = lowerSet.size === exactSet.size;
  if (!canMergeMultiSeries) {
    const merged = new Map<string, { label: string; value: number | null }>();
    for (let i = 0; i < filteredLabels.length; i++) {
      const lbl = filteredLabels[i];
      const key = lbl.toLowerCase();
      const val = filteredValues[i];
      const existing = merged.get(key);
      if (!existing) {
        merged.set(key, { label: lbl, value: val });
      } else {
        // Prefer mixed-case label over ALL-CAPS/all-lower when merging case duplicates.
        const isMixed = (s: string) => s !== s.toUpperCase() && s !== s.toLowerCase();
        const preferred = !isMixed(existing.label) && isMixed(lbl) ? lbl : existing.label;
        merged.set(key, {
          label: preferred,
          value: existing.value != null && val != null ? existing.value + val : (existing.value ?? val),
        });
      }
    }
    labels = Array.from(merged.values()).map((e) => e.label);
    values = Array.from(merged.values()).map((e) => e.value);
  }
  if (labels.length < 2) return null;

  const seriesName = colLabel(stripMarkdownEmphasis(table.columns[chosenIdx]));
  const xColName = table.columns[labelIdx];

  // Scatter plots X vs Y using two numeric columns when available.
  if (resolvedKind === "scatter") {
    const otherNumeric = numericIndices.find((i) => i !== chosenIdx);
    const xSourceIdx = otherNumeric ?? chosenIdx;
    const xs = canMergeMultiSeries
      ? keptRows.map((r, idx) => (otherNumeric != null ? parseNumeric(r[xSourceIdx]) : idx + 1))
      : labels.map((_, idx) => idx + 1);
    const xLabel = otherNumeric != null ? colLabel(stripMarkdownEmphasis(table.columns[otherNumeric])) : xColName;
    return {
      kind: "scatter",
      title: formatChartTitle(table.title, seriesName, xLabel),
      x: xLabel,
      labels,
      xs,
      series: [{ name: seriesName, values }],
      as_of: table.asOf ?? null,
      sql: table.query ?? null,
      rows: filteredSummary ? labels.length : table.rows.length,
      shown: labels.length,
    };
  }

  // Grouped / stacked bars include up to 4 numeric columns when multiple exist.
  const useMultiSeries =
    (resolvedKind === "grouped_bar" || resolvedKind === "stacked_bar") &&
    numericIndices.length > 1 &&
    canMergeMultiSeries;
  const seriesCols = useMultiSeries
    ? [chosenIdx, ...numericIndices.filter((i) => i !== chosenIdx)].slice(0, 4)
    : [chosenIdx];
  const series = useMultiSeries
    ? seriesCols.map((ci) => ({
        name: colLabel(stripMarkdownEmphasis(table.columns[ci])),
        values: keptRows.map((r) => parseNumeric(r[ci])),
      }))
    : [{ name: seriesName, values }];

  const chartKind: AskChart["kind"] =
    resolvedKind === "hbar" || resolvedKind === "stacked_bar" || resolvedKind === "grouped_bar"
      ? "bar"
      : resolvedKind;
  const spec: AskChart["spec"] =
    resolvedKind === "hbar"
      ? { kind: "bar" as const, x: xColName, y: series.map((s) => s.name), horizontal: true }
      : resolvedKind === "stacked_bar"
        ? { kind: "bar" as const, x: xColName, y: series.map((s) => s.name), stacked: true }
        : resolvedKind === "grouped_bar"
          ? { kind: "bar" as const, x: xColName, y: series.map((s) => s.name), stacked: false }
          : undefined;

  return {
    kind: chartKind,
    title: formatChartTitle(table.title, seriesName, xColName),
    x: xColName,
    labels,
    series,
    ...(spec ? { spec } : {}),
    as_of: table.asOf ?? null,
    sql: table.query ?? null,
    rows: filteredSummary ? labels.length : table.rows.length,
    shown: labels.length,
  };
}

function flattenWorkItems(answer: Answer | undefined): FlatWorkItem[] {
  const out: FlatWorkItem[] = [];
  (answer?.work_items ?? []).forEach((g, gi) => {
    (g.items ?? []).forEach((it, wi) => {
      if (!it.text?.trim()) return;
      out.push({
        id: `work-${gi}-${wi}`,
        groupTitle: g.title || "Action item",
        source: it.source,
        who: it.who,
        when: it.when,
        text: it.text.trim(),
        openUrl: safeHref(it.open_url) ?? null,
      });
    });
  });
  return out;
}

/** Humanize raw snake_case key:value pairs inside timeline/ERP detail snippets (e.g. "po_number: 123 · ordered_quantity: 5"). */
function humanizeTimelineDetail(raw: string): string {
  if (!raw) return "";
  return raw.replace(/\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\s*:/g, (_m, key: string) => `${colLabel(key)}:`);
}

function normalizeEmailDedupeSubject(title: string): string {
  return title
    .replace(/^(?:(?:re|fwd|fw)\s*:\s*)+/i, "")
    .replace(/\s+/g, " ")
    .trim()
    .toLowerCase();
}

function normalizeTimelineTitle(title: string): string {
  return title.replace(/\s+/g, " ").trim().toLowerCase();
}

function timelineEntryRichness(entry: TimelineEntry): number {
  let score = 0;
  if (entry.external && entry.openUrl) score += 4000;
  else if (entry.openUrl) score += 2000;
  if (entry.source) score += 1000;
  if (entry.handle) score += 400;
  if (entry.recordRef) score += 200;
  return score + Math.min(entry.detail.length, 500);
}

function mergeTimelineEntries(existing: TimelineEntry, candidate: TimelineEntry): TimelineEntry {
  const preferCandidate = timelineEntryRichness(candidate) > timelineEntryRichness(existing);
  const primary = preferCandidate ? candidate : existing;
  const secondary = preferCandidate ? existing : candidate;
  return {
    ...primary,
    detail: primary.detail || secondary.detail,
    source: primary.source || secondary.source,
    openUrl: primary.openUrl || secondary.openUrl,
    handle: primary.handle ?? secondary.handle,
    recordRef: primary.recordRef ?? secondary.recordRef,
    external: Boolean(primary.external || (!primary.openUrl && secondary.external)),
  };
}

/** Party code -> party name, from the answer's own rows: a table with a code column
 * (``supplier_code``, ``customer_code``, ``code``) beside its name column (``supplier``,
 * ``customer``, ``name``). Only names the answer read; a code with two names is left out. */
export function partyNamesFromRows(answer: Answer | undefined): Map<string, string> {
  const out = new Map<string, string>();
  const clash = new Set<string>();
  for (const t of answer?.cited ?? []) {
    const cols = (t.columns ?? []).map((c) => c.toLowerCase());
    cols.forEach((c, ci) => {
      if (!/(?:^|_)code$/.test(c)) return;
      const base = c.replace(/_?code$/, "");
      const ni = base ? cols.indexOf(base) : -1;
      const nameIdx = ni >= 0 ? ni : cols.indexOf("name");
      if (nameIdx < 0) return;
      for (const r of t.rows ?? []) {
        const code = (r[ci] ?? "").toString().trim().toUpperCase();
        const name = (r[nameIdx] ?? "").toString().trim();
        if (!code || !name) continue;
        const had = out.get(code);
        if (had && had !== name) clash.add(code);
        else out.set(code, name);
      }
    });
  }
  for (const c of clash) out.delete(c);
  return out;
}

/** A name as written in a source system, spaced as people write it: "Robertet, Inc.(ACH)"
 * reads "Robertet, Inc. (ACH)". Only a bracket glued to a letter or full stop and opening
 * on a letter is spaced; nothing else in the name changes. */
export function spacedName(name: string): string {
  return name.replace(/\(\s*\(/g, "(").replace(/([A-Za-z.])\s*\((?=[A-Za-z])/g, "$1 (");
}

const DAY_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

/** A calendar day as people read it ("27 Nov 2026", as the evidence says rows); anything else as given. */
function saidDay(v: string): string {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v.trim());
  if (!m || +m[2] < 1 || +m[2] > 12) return v;
  return `${+m[3]} ${DAY_MONTHS[+m[2] - 1]} ${m[1]}`;
}

function extractTimeline(
  answer: Answer | undefined,
  table: NormalizedTable | null,
  evidence: EvidenceItem[],
  workItems: FlatWorkItem[],
): TimelineEntry[] {
  const entries: TimelineEntry[] = [];
  const partyNames = partyNamesFromRows(answer);
  const seen = new Map<string, number>();
  const seenMail = new Map<string, number>();
  const mailKeyByIdx = new Map<number, string>();
  const seenMinuteTitle = new Map<string, number[]>();
  const pushUnique = (entry: TimelineEntry, mailDedupeKey?: string) => {
    const mergeAt = (idx: number) => {
      entries[idx] = mergeTimelineEntries(entries[idx], entry);
    };
    if (mailDedupeKey) {
      const existingMailIdx = seenMail.get(mailDedupeKey);
      if (existingMailIdx !== undefined) {
        mergeAt(existingMailIdx);
        return;
      }
    }
    const key = `${(entry.handle || entry.title).toLowerCase()}::${entry.sortMs}`;
    const existingExactIdx = seen.get(key);
    if (existingExactIdx !== undefined) {
      mergeAt(existingExactIdx);
      return;
    }
    const normTitle = normalizeTimelineTitle(entry.title);
    const minuteTitleKey = normTitle ? `${Math.floor(entry.sortMs / 60000)}::${normTitle}` : "";
    if (minuteTitleKey) {
      const candidates = seenMinuteTitle.get(minuteTitleKey);
      if (candidates) {
        const matchIdx = candidates.find((idx) => {
          const prev = entries[idx];
          const prevMailKey = mailKeyByIdx.get(idx);
          if (mailDedupeKey && prevMailKey && prevMailKey !== mailDedupeKey) {
            return false;
          }
          if (
            prev.handle &&
            entry.handle &&
            prev.handle.toLowerCase() !== entry.handle.toLowerCase()
          ) {
            return false;
          }
          if (
            prev.recordRef?.value &&
            entry.recordRef?.value &&
            prev.recordRef.value.toLowerCase() !== entry.recordRef.value.toLowerCase()
          ) {
            return false;
          }
          return true;
        });
        if (matchIdx !== undefined) {
          mergeAt(matchIdx);
          if (mailDedupeKey) {
            if (!seenMail.has(mailDedupeKey)) seenMail.set(mailDedupeKey, matchIdx);
            if (!mailKeyByIdx.has(matchIdx)) mailKeyByIdx.set(matchIdx, mailDedupeKey);
          }
          return;
        }
      }
    }
    const newIdx = entries.length;
    entries.push(entry);
    seen.set(key, newIdx);
    if (mailDedupeKey) {
      seenMail.set(mailDedupeKey, newIdx);
      mailKeyByIdx.set(newIdx, mailDedupeKey);
    }
    if (minuteTitleKey) {
      const list = seenMinuteTitle.get(minuteTitleKey);
      if (list) list.push(newIdx);
      else seenMinuteTitle.set(minuteTitleKey, [newIdx]);
    }
  };

  // the record numbers dated evidence items stand for (their titles: "Purchase order PO5483 · ...")
  const evidenceNumbers = new Set(
    evidence
      .filter((it) => (it.when ?? "").trim())
      .flatMap((it) => it.title.split(/[\s·,]+/).filter(isRecordNumber).map((w) => w.toLowerCase())),
  );
  if (table && table.rows.length > 0) {
    const hasValidDate = (ci: number) => table.rows.some((r) => parseDateMs(r[ci]) !== null);
    let dateColIdx = table.columns.findIndex(
      (col, ci) => DATE_COL_NAME_RE.test(stripMarkdownEmphasis(col)) && hasValidDate(ci),
    );
    if (dateColIdx === -1) {
      dateColIdx = table.columns.findIndex((_, ci) => hasValidDate(ci));
    }
    if (dateColIdx !== -1) {
      const monthOnly = isMonthStartColumn(table.columns[dateColIdx], table.rows, dateColIdx);
      const labelColIdx =
        table.columns.findIndex((_, idx) => idx !== dateColIdx) !== -1
          ? table.columns.findIndex((_, idx) => idx !== dateColIdx)
          : dateColIdx;
      table.rows.forEach((row, idx) => {
        const rawDate = row[dateColIdx];
        const ms = parseDateMs(rawDate);
        if (ms === null) return;
        const details = table.columns
          .map((col, ci) =>
            ci === dateColIdx || ci === labelColIdx || row[ci] == null
              ? ""
              : `${colLabel(stripMarkdownEmphasis(col))} ${saidDay(stripMarkdownEmphasis(formatCellValue(row[ci], col)))}`,
          )
          .filter(Boolean)
          .slice(0, 4)
          .join(" · ");
        const rawLabel = row[labelColIdx];
        const formattedTitle =
          rawLabel == null
            ? `Item ${idx + 1}`
            : labelColIdx === dateColIdx
              ? stripMarkdownEmphasis(formatCellValue(rawLabel, table.columns[labelColIdx], { monthOnly }))
              : stripMarkdownEmphasis(formatCellValue(rawLabel, table.columns[labelColIdx]));
        let recordRef: { value: string; kind: string } | null = null;
        for (let ci = 0; ci < table.columns.length; ci++) {
          const val = row[ci] == null ? "" : stripMarkdownEmphasis(String(row[ci]));
          if (isIdColumn(table.columns[ci]) && val && isRecordNumber(val)) {
            recordRef = { value: val, kind: colLabel(table.columns[ci]) };
            break;
          }
        }
        // a record the answer's evidence also lists is said once, as the evidence says it
        // (its row in words, ``ask_evidence._row_snapshot``)
        if (recordRef && evidenceNumbers.has(recordRef.value.toLowerCase())) return;
        pushUnique({
          id: `row-${idx}`,
          dateRaw: String(rawDate),
          monthOnly,
          sortMs: ms,
          title: formattedTitle || String(rawLabel ?? `Item ${idx + 1}`),
          detail: details || colLabel(table.columns[dateColIdx]),
          recordRef,
        });
      });
    }
  }

  answer?.facts?.forEach((fact, fi) => {
    const sourceDate = fact.sources.find((s) => s.as_of)?.as_of;
    const textDate = ISO_DATE_RE.exec(fact.text)?.[1] ?? MONTH_YEAR_RE.exec(fact.text)?.[0];
    const dateRaw = textDate || sourceDate;
    if (!dateRaw) return;
    const ms = parseDateMs(dateRaw);
    if (ms === null) return;
    const firstSource = fact.sources[0];
    const openUrl = safeHref(firstSource?.open_url) ?? null;
    pushUnique({
      id: `fact-${fi}`,
      dateRaw,
      sortMs: ms,
      title: fact.text,
      detail: fact.sources.map((s) => s.label).filter(Boolean).join(", "),
      source: firstSource?.system,
      openUrl,
      handle: firstSource?.handle ?? null,
      external: Boolean(openUrl && /^https:\/\//i.test(openUrl)),
    });
  });

  // Include dated evidence items (emails, Teams messages, meetings, files, ERP docs).
  evidence.forEach((item, ei) => {
    const rawWhen = (item.when ?? "").trim();
    if (!rawWhen) return;
    const extracted = parseDateMs(rawWhen) !== null ? rawWhen : (ISO_DATE_RE.exec(rawWhen)?.[1] ?? MONTH_YEAR_RE.exec(rawWhen)?.[0] ?? "");
    const ms = parseDateMs(extracted);
    if (ms === null) return;
    const ext = safeHref(item.external_url) ?? (item.handle.startsWith("https://") ? safeHref(item.handle) : null);
    const fallbackExact =
      !ext && !item.open_url && !item.handle.startsWith("https://")
        ? exactRecordHref(
            item.handle,
            extractRecordIdentity({
              handle: item.handle,
              system: item.system,
              label: item.kind,
              title: item.title,
              who: item.who,
            }),
          )
        : null;
    const openUrl = item.can_open === false ? null : ext ?? safeHref(item.open_url) ?? safeHref(fallbackExact) ?? null;
    // an event names its party: the item's own, else the name the answer's rows give its code
    const code = (item.who ? null : extractRecordIdentity({ handle: item.handle, system: item.system, label: item.kind, title: item.title, who: item.who }).partyCode)?.trim().toUpperCase();
    const named = code ? partyNames.get(code) : undefined;
    const baseTitle = cleanEvidenceTitle(item);
    const cleanTitle = spacedName(named && !baseTitle.toLowerCase().includes(named.toLowerCase()) ? `${baseTitle} · ${named}` : baseTitle);
    const cleanWho = spacedName(item.who ? cleanSenderName(item.who) || item.who : "");
    const cleanExcerpt = item.system === "Email" ? cleanEvidenceExcerpt(item.excerpt) : humanizeTimelineDetail((item.excerpt ?? "").trim());
    // the party the title already names is not said again under it
    const whoShown = cleanWho && !cleanTitle.toLowerCase().includes(cleanWho.toLowerCase()) ? cleanWho : "";
    const detailParts = [whoShown, cleanExcerpt].filter((v): v is string => Boolean(v && v.trim()));
    const mailDedupeKey =
      item.system === "Email"
        ? `mail::${normalizeEmailDedupeSubject(cleanTitle)}::${cleanWho.toLowerCase()}::${Math.floor(ms / 60000)}`
        : undefined;
    pushUnique(
      {
        id: `evidence-${ei}`,
        dateRaw: extracted,
        sortMs: ms,
        title: cleanTitle,
        detail: detailParts.join(" · "),
        source: groupLabelFor(item),
        openUrl,
        handle: item.handle,
        external: Boolean(ext),
      },
      mailDedupeKey,
    );
  });

  // Include dated work items.
  workItems.forEach((wi) => {
    const rawDate =
      (wi.when && (parseDateMs(wi.when) !== null ? wi.when : (ISO_DATE_RE.exec(wi.when)?.[1] ?? MONTH_YEAR_RE.exec(wi.when)?.[0]))) ||
      ISO_DATE_RE.exec(wi.text)?.[1] ||
      MONTH_YEAR_RE.exec(wi.text)?.[0] ||
      "";
    const ms = parseDateMs(rawDate);
    if (ms === null) return;
    const detailParts = [wi.groupTitle, wi.who].filter((v): v is string => Boolean(v && v.trim()));
    pushUnique({
      id: wi.id,
      dateRaw: rawDate,
      sortMs: ms,
      title: wi.text,
      detail: detailParts.join(" · "),
      source: wi.source || wi.groupTitle,
      openUrl: wi.openUrl,
      external: Boolean(wi.openUrl && /^https:\/\//i.test(wi.openUrl)),
    });
  });

  return entries;
}

type RowRecordTarget =
  | { kind: "subject"; objectId: string; openUrl: string; label: string }
  | { kind: "number"; value: string; colKind: string };

function findRowRecordTarget(
  table: NormalizedTable,
  row: (string | number | null)[],
  subjects: ObjectRef[],
): RowRecordTarget | null {
  const normCode = (s: string) => s.replace(/[^a-z0-9]/gi, "").toLowerCase();

  // Check the row's own ID column first so a row identifying PO-1099 never binds to a different subject (e.g. PO-1042).
  let firstIdTarget: { value: string; colKind: string } | null = null;
  for (let ci = 0; ci < table.columns.length; ci++) {
    const col = table.columns[ci];
    const raw = row[ci] == null ? "" : stripMarkdownEmphasis(String(row[ci]));
    if (isIdColumn(col) && raw && isRecordNumber(raw)) {
      firstIdTarget = { value: raw, colKind: colLabel(col) };
      break;
    }
  }

  if (firstIdTarget) {
    const targetNorm = normCode(firstIdTarget.value);
    for (const sub of subjects) {
      const lbl = sub.label.trim();
      if (lbl && (lbl.toLowerCase() === firstIdTarget.value.toLowerCase() || normCode(lbl) === targetNorm)) {
        return { kind: "subject", objectId: sub.object_id, openUrl: sub.open_url, label: sub.label };
      }
    }
    return { kind: "number", value: firstIdTarget.value, colKind: firstIdTarget.colKind };
  }

  if (subjects.length > 0) {
    const cellVals = row
      .map((c) => (c == null ? "" : stripMarkdownEmphasis(String(c)).toLowerCase()))
      .filter(Boolean);
    // Exact cell match first.
    for (const sub of subjects) {
      const lbl = sub.label.trim().toLowerCase();
      if (lbl && cellVals.some((v) => v === lbl)) {
        return { kind: "subject", objectId: sub.object_id, openUrl: sub.open_url, label: sub.label };
      }
    }
    // Non-exact match only when subject label is substantial (>=4 chars) and contained inside a cell value (never lbl.includes(v)).
    for (const sub of subjects) {
      const lbl = sub.label.trim().toLowerCase();
      if (lbl.length >= 4 && cellVals.some((v) => v.includes(lbl))) {
        return { kind: "subject", objectId: sub.object_id, openUrl: sub.open_url, label: sub.label };
      }
    }
  }

  return null;
}

function toEvidenceDrawerSource(item: EvidenceItem): Source {
  const fields: Record<string, string> = {};
  if (item.who) fields.from = item.who;
  if (item.external_url) fields.original_url = item.external_url;
  return {
    system: item.system,
    handle: item.handle,
    label: cleanEvidenceTitle(item) || item.kind,
    quote: item.excerpt ?? null,
    fields: Object.keys(fields).length > 0 ? fields : null,
    open_url: item.external_url ?? item.open_url ?? null,
    as_of: item.when ?? null,
  };
}

function normalizeServerChartKind(chart: AskChart): SwitcherChartKind {
  const k = String(chart.kind ?? "").toLowerCase();
  if (k === "area") return "area";
  if (k === "line") return "line";
  if (k === "donut") return "donut";
  if (k === "pie") return "pie";
  if (k === "waterfall") return "waterfall";
  if (k === "scatter") return "scatter";
  if (chart.spec?.horizontal) return "hbar";
  if (chart.spec?.stacked) return "stacked_bar";
  if ((chart.series?.length ?? 0) > 1 && k === "bar") return "grouped_bar";
  return "bar";
}

export function applyChartKindOverride(base: AskChart, kind: SwitcherChartKind): AskChart {
  const baseSpec = base.spec ?? {
    kind: "bar",
    x: base.x,
    y: base.series.map((s) => s.name),
  };
  if (kind === "hbar") {
    return { ...base, kind: "bar", spec: { ...baseSpec, kind: "bar", horizontal: true, stacked: false } };
  }
  if (kind === "stacked_bar") {
    return { ...base, kind: "bar", spec: { ...baseSpec, kind: "bar", horizontal: false, stacked: true } };
  }
  if (kind === "grouped_bar") {
    return { ...base, kind: "bar", spec: { ...baseSpec, kind: "bar", horizontal: false, stacked: false } };
  }
  if (kind === "bar") {
    return {
      ...base,
      kind: "bar",
      spec: base.spec ? { ...base.spec, kind: "bar", horizontal: false, stacked: false } : undefined,
    };
  }
  if (kind === "scatter") {
    const xs = base.xs ?? base.labels.map((_, idx) => idx + 1);
    return {
      ...base,
      kind: "scatter",
      xs,
      spec: base.spec ? { ...base.spec, kind: "scatter", horizontal: false, stacked: false } : undefined,
    };
  }
  return {
    ...base,
    kind,
    spec: base.spec ? { ...base.spec, kind, horizontal: false, stacked: false } : undefined,
  };
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to execCommand fallback for non-HTTPS or test environments.
  }
  try {
    const el = document.createElement("textarea");
    el.value = text;
    el.setAttribute("readonly", "");
    el.style.position = "absolute";
    el.style.left = "-9999px";
    document.body.appendChild(el);
    el.select();
    const ok = document.execCommand("copy");
    el.remove();
    return ok;
  } catch {
    return false;
  }
}

/**
 * Interactive multi-view display switcher (`Brief | Table | Chart | Cards | Timeline | Evidence`)
 * for any Ask response or structured table payload.
 */
export function AskDisplaySwitcher({
  answer,
  title,
  columns,
  rows,
  defaultView = "brief",
  view: controlledView,
  onViewChange,
  briefContent,
  turnSteps,
  priorEvidence,
  className,
}: AskDisplaySwitcherProps) {
  const later = useLater();
  // a number found to match no record is plain text from then on (``markUnmatched``)
  useUnmatchedVersion();
  const { openRecord } = useW();
  const [internalView, setInternalView] = React.useState<AskDisplayFormatId>(defaultView);
  React.useEffect(() => {
    setInternalView(defaultView);
  }, [defaultView]);
  const activeView = controlledView ?? internalView;

  const setView = React.useCallback(
    (next: AskDisplayFormatId) => {
      if (controlledView === undefined) setInternalView(next);
      onViewChange?.(next);
    },
    [controlledView, onViewChange],
  );

  const [activeTableIdx, setActiveTableIdx] = React.useState(0);
  const [tableFilter, setTableFilter] = React.useState("");
  const [sortCol, setSortCol] = React.useState<number | null>(null);
  const [sortDir, setSortDir] = React.useState<"asc" | "desc">("asc");
  const [activeChartIdx, setActiveChartIdx] = React.useState(0);
  const [chartKindOverride, setChartKindOverride] = React.useState<SwitcherChartKind | null>(null);
  const [chartMetricCol, setChartMetricCol] = React.useState<number | null>(null);
  const [chartKindMenuOpen, setChartKindMenuOpen] = React.useState(false);
  const [chartMetricMenuOpen, setChartMetricMenuOpen] = React.useState(false);
  const chartMenuRef = React.useRef<HTMLDivElement>(null);
  const [timelineDesc, setTimelineDesc] = React.useState(false);
  const [copiedCsv, setCopiedCsv] = React.useState(false);
  const [showAllCards, setShowAllCards] = React.useState(false);
  const [expandedCards, setExpandedCards] = React.useState<Record<number, boolean>>({});
  const [inspectingEvidence, setInspectingEvidence] = React.useState<EvidenceItem | null>(null);
  const [moreTablesOpen, setMoreTablesOpen] = React.useState(false);
  const moreTablesRef = React.useRef<HTMLDivElement>(null);

  React.useEffect(() => {
    if (!moreTablesOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (moreTablesRef.current && !moreTablesRef.current.contains(e.target as Node)) {
        setMoreTablesOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMoreTablesOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [moreTablesOpen]);

  React.useEffect(() => {
    if (!chartKindMenuOpen && !chartMetricMenuOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (chartMenuRef.current && !chartMenuRef.current.contains(e.target as Node)) {
        setChartKindMenuOpen(false);
        setChartMetricMenuOpen(false);
      }
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setChartKindMenuOpen(false);
        setChartMetricMenuOpen(false);
      }
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [chartKindMenuOpen, chartMetricMenuOpen]);

  const dataResetKey = answer ? (answer.answer_id ?? answer) : null;
  React.useEffect(() => {
    setActiveTableIdx(0);
    setActiveChartIdx(0);
    setChartKindOverride(null);
    setChartMetricCol(null);
    setChartKindMenuOpen(false);
    setChartMetricMenuOpen(false);
    setMoreTablesOpen(false);
    setSortCol(null);
    setSortDir("asc");
    setTableFilter("");
    setShowAllCards(false);
    setExpandedCards({});
    setInspectingEvidence(null);
  }, [dataResetKey, columns, rows]);

  const tables = React.useMemo(
    () => extractAllTables(answer, title, columns, rows),
    [answer, columns, rows, title],
  );
  const safeTableIdx = tables.length > 0 ? Math.min(activeTableIdx, tables.length - 1) : 0;
  const table = tables[safeTableIdx] ?? null;

  const selectTableIndex = React.useCallback((idx: number) => {
    setActiveTableIdx(idx);
    setSortCol(null);
    setShowAllCards(false);
    setExpandedCards({});
  }, []);

  React.useEffect(() => {
    setShowAllCards(false);
    setExpandedCards({});
  }, [tableFilter]);

  const chartMetricCols = React.useMemo(() => getChartableNumericColumns(table), [table]);
  const activeMetricCol =
    chartMetricCol != null && chartMetricCols.includes(chartMetricCol)
      ? chartMetricCol
      : table && chartMetricCols.length > 0
        ? defaultMetricColumn(table, chartMetricCols)
        : null;
  const cardColumns = React.useMemo(() => (table ? selectCardColumns(table) : []), [table]);
  const hiddenCardColumns = React.useMemo(() => {
    if (!table) return [];
    const shown = new Set([0, ...cardColumns]);
    return table.columns.map((_, idx) => idx).filter((idx) => !shown.has(idx));
  }, [table, cardColumns]);

  // party names as people say them, per text column: "P.R. Resources", not "... (CAD)"
  const shownNames = React.useMemo(() => {
    if (!table) return [] as Map<string, string>[];
    return table.columns.map((col, ci) => {
      const m = new Map<string, string>();
      if (isIdColumn(col)) return m;
      const vals = [...new Set(table.rows.map((r) => (r[ci] == null ? "" : String(r[ci]))).filter(Boolean))];
      const shown = displayNames(vals);
      vals.forEach((v, i) => { if (shown[i] !== v) m.set(v, shown[i]); });
      return m;
    });
  }, [table]);
  const nameShown = (ci: number, raw: string | number | null | undefined, text: string) =>
    (raw == null ? undefined : shownNames[ci]?.get(String(raw))) ?? text;

  const filteredAndSortedRows = React.useMemo(() => {
    if (!table) return [];
    const q = tableFilter.trim().toLowerCase();
    const filtered = q
      ? table.rows.filter((r) =>
          r.some((cell) => String(cell ?? "").toLowerCase().includes(q)),
        )
      : [...table.rows];
    if (sortCol === null || sortCol >= table.columns.length) return filtered;
    const mult = sortDir === "asc" ? 1 : -1;
    return [...filtered].sort((a, b) => compareCells(a[sortCol], b[sortCol]) * mult);
  }, [sortCol, sortDir, table, tableFilter]);

  const narrative = answer?.direct_answer?.trim() || "";
  const facts = answer?.facts ?? [];
  const subjects = answer?.subjects ?? [];
  const evidence = React.useMemo(
    () => deduplicateEvidence(answer?.evidence ?? []),
    [answer?.evidence],
  );
  const workItems = React.useMemo(() => flattenWorkItems(answer), [answer]);
  const citedTables = answer?.cited ?? [];
  // a read with no statement is a search (a name looked up across kinds of records): the
  // searches over the same kinds are one line, "Searched across ...", with their records added
  const dataQueryTables = React.useMemo(() => {
    const all = evidence.length > 0
      ? citedTables.map((ct, origIdx) => ({ ct, origIdx, searches: 0 })).filter(({ ct }) => !!ct.query || ct.about !== "mail, Teams and documents")
      : citedTables.map((ct, origIdx) => ({ ct, origIdx, searches: 0 }));
    const out: { ct: (typeof citedTables)[number]; origIdx: number; searches: number }[] = [];
    const byAbout = new Map<string, number>();
    for (const r of all) {
      if (r.ct.query) {
        out.push(r);
        continue;
      }
      const key = (r.ct.about ?? "").trim().toLowerCase();
      const at = byAbout.get(key);
      if (at === undefined) {
        byAbout.set(key, out.length);
        out.push({ ...r, searches: 1 });
      } else {
        const had = out[at];
        out[at] = { ...had, searches: had.searches + 1, ct: { ...had.ct, records: (had.ct.records ?? 0) + (r.ct.records ?? 0) } };
      }
    }
    return out;
  }, [citedTables, evidence.length]);

  const timelineItems = React.useMemo(() => {
    const items = extractTimeline(answer, table, evidence, workItems);
    return [...items].sort((a, b) =>
      timelineDesc ? b.sortMs - a.sortMs : a.sortMs - b.sortMs,
    );
  }, [answer, table, evidence, workItems, timelineDesc]);

  const serverCharts = answer?.charts ?? [];
  const safeChartIdx = serverCharts.length > 0 ? Math.min(activeChartIdx, serverCharts.length - 1) : 0;
  const baseServerChart = serverCharts[safeChartIdx] ?? null;
  const autoChartKind: SwitcherChartKind = React.useMemo(
    () => (baseServerChart ? normalizeServerChartKind(baseServerChart) : pickDefaultChartKind(table, activeMetricCol)),
    [activeMetricCol, baseServerChart, table],
  );
  const effectiveChartKind: SwitcherChartKind = chartKindOverride ?? autoChartKind;

  // a chart is one the answer drew (``answer.charts``: the model chose to make it); the app
  // never makes one from a table's rows (owner 12-09: charts nobody asked for)
  const activeChart: AskChart | null = React.useMemo(() => {
    if (!baseServerChart) return null;
    if (chartKindOverride === null) return baseServerChart;
    return applyChartKindOverride(baseServerChart, chartKindOverride);
  }, [baseServerChart, chartKindOverride]);

  const availableChartKinds = React.useMemo(() => {
    const hasMultiSeries =
      baseServerChart
        ? (baseServerChart.series?.length ?? 0) > 1
        : chartMetricCols.length > 1;
    const hasScatter =
      baseServerChart
        ? Boolean(baseServerChart.xs?.length || (baseServerChart.series?.length ?? 0) > 1)
        : chartMetricCols.length > 1;
    return CHART_KIND_OPTIONS.filter((opt) => {
      if ((opt.id === "grouped_bar" || opt.id === "stacked_bar") && !hasMultiSeries) return false;
      if (opt.id === "scatter" && !hasScatter) return false;
      return true;
    });
  }, [baseServerChart, chartMetricCols.length]);

  const toggleSort = (colIndex: number) => {
    setExpandedCards({});
    if (sortCol === colIndex) {
      setSortDir((prev) => (prev === "asc" ? "desc" : "asc"));
    } else {
      setSortCol(colIndex);
      setSortDir("asc");
    }
  };

  const handleCopyCsv = async () => {
    if (!table) return;
    const csv = toCsv(table.columns, filteredAndSortedRows);
    if (await copyText(csv)) {
      setCopiedCsv(true);
      later(() => setCopiedCsv(false), 1800);
    }
  };

  const handleDownloadCsv = () => {
    if (!table) return;
    const csv = toCsv(table.columns, filteredAndSortedRows);
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = fileName(table.title, "csv");
    document.body.appendChild(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const hasTableRows = Boolean(table && table.rows.length > 0);
  const stateCardCount = answer?.state_cards?.length ?? 0;
  const fallbackCardKind: "work" | "evidence" | "subjects" | null = hasTableRows
    ? null
    : workItems.length > 0
      ? "work"
      : evidence.length > 0
        ? "evidence"
        : subjects.length > 0
          ? "subjects"
          : null;
  const totalCardCount =
    stateCardCount +
    (hasTableRows
      ? table!.rows.length
      : fallbackCardKind === "work"
        ? workItems.length
        : fallbackCardKind === "evidence"
          ? evidence.length
          : fallbackCardKind === "subjects"
            ? subjects.length
            : 0);

  const cleanTurnSteps = React.useMemo(
    () =>
      (turnSteps ?? [])
        .map((s) => scrubProgressUuids(s).replace(/…$/, "").trim())
        .filter((s) => s.length > 0 && s !== "Reading your question" && s !== "Writing the answer"),
    [turnSteps],
  );
  const priorEv = React.useMemo(
    () => (evidence.length === 0 ? deduplicateEvidence(priorEvidence ?? []) : []),
    [evidence.length, priorEvidence],
  );

  const canShowTable = tables.length > 0;
  // a chart the answer drew always shows; one made here from the table only when its rows are
  // groups to compare (one row per invoice or order is a list, not a chart: 12-05 owner)
  const groupedRows = Boolean(table && !rowsAreRecords(table));
  const canShowChart = serverCharts.length > 0;
  const canShowCards = totalCardCount > 0;
  const canShowTimeline = timelineItems.length > 0;
  const canShowEvidence =
    evidence.length > 0 ||
    dataQueryTables.length > 0 ||
    facts.length > 0 ||
    subjects.length > 0 ||
    cleanTurnSteps.length > 0 ||
    priorEv.length > 0;

  const visibleFormats = React.useMemo(
    () =>
      DISPLAY_FORMATS.filter((fmt) => {
        if (fmt.id === "table") return canShowTable;
        if (fmt.id === "chart") return canShowChart;
        if (fmt.id === "cards") return canShowCards;
        if (fmt.id === "timeline") return canShowTimeline;
        if (fmt.id === "evidence") return canShowEvidence;
        return true;
      }),
    [canShowTable, canShowChart, canShowCards, canShowTimeline, canShowEvidence],
  );

  const resolvedView: AskDisplayFormatId = visibleFormats.some((f) => f.id === activeView)
    ? activeView
    : "brief";

  const tableStringRows = React.useMemo(
    () => (table ? table.rows.map((r) => r.map((c) => (c == null ? null : String(c)))) : []),
    [table],
  );
  const monthStartCols = React.useMemo(
    () => (table ? table.columns.map((col, ci) => isMonthStartColumn(col, tableStringRows, ci)) : []),
    [table, tableStringRows],
  );
  const numericCols = React.useMemo(
    () =>
      table
        ? table.columns.map(
            (col, ci) =>
              !isIdColumn(col) &&
              !isNonMetricColumn(col) &&
              table.rows.some((r) => parseNumeric(r[ci]) !== null) &&
              table.rows.every((r) => r[ci] == null || String(r[ci]).trim() === "" || parseNumeric(r[ci]) !== null),
          )
        : [],
    [table],
  );

  const counts: Partial<Record<AskDisplayFormatId, number>> = {
    table: table?.rows.length,
    chart: serverCharts.length > 1 ? serverCharts.length : undefined,
    cards: totalCardCount,
    timeline: timelineItems.length,
    evidence:
      evidence.length > 0
        ? evidence.length
        : facts.length + dataQueryTables.length > 0
          ? facts.length + dataQueryTables.length
          : priorEv.length > 0
            ? priorEv.length
            : cleanTurnSteps.length,
  };

  const embedded = briefContent !== undefined;

  const openEvidenceItem = (item: EvidenceItem) => {
    if (item.can_open === false) return;
    const ext = safeHref(item.external_url) ?? (item.handle.startsWith("https://") ? safeHref(item.handle) : null);
    if (ext) {
      openInTab(ext);
      return;
    }
    const openHref = safeHref(item.open_url);
    const internalRouteHref = openHref && !openHref.startsWith("/source") && openHref.startsWith("/") ? openHref : null;
    const identity = extractRecordIdentity({
      handle: item.handle,
      system: item.system,
      label: item.kind,
      title: item.title,
      who: item.who,
    });
    const exactHref = !item.handle.startsWith("https://") ? exactRecordHref(item.handle, identity) : null;
    const sheetTarget = resolveInternalRecordTarget(item, internalRouteHref, exactHref);
    if (sheetTarget) {
      openRecord(sheetTarget.handle, sheetTarget.page);
      return;
    }
    setInspectingEvidence(item);
  };

  const tablePickerLabels = React.useMemo(() => disambiguateTableLabels(tables), [tables]);

  const renderTablePicker = (testIdPrefix: string) => {
    if (tables.length <= 1) return null;
    // Keep at most 3 key tabs inline and collapse extra raw tool-call tables into a clean dropdown.
    const MAX_INLINE = 3;
    const inlineIndices =
      tables.length <= MAX_INLINE
        ? tables.map((_, idx) => idx)
        : [0, 1, 2];
    const overflowIndices = tables.length <= MAX_INLINE ? [] : tables.map((_, idx) => idx).slice(MAX_INLINE);
    const activeInOverflow = overflowIndices.includes(safeTableIdx);
    const activeOverflowLabel = activeInOverflow ? (tablePickerLabels[safeTableIdx] || `Table ${safeTableIdx + 1}`) : null;
    return (
      <div
        role="group"
        aria-label="Select table"
        data-testid={`${testIdPrefix}-table-picker`}
        className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-border/50 pb-1.5"
      >
        {inlineIndices.map((idx) => {
          const t = tables[idx];
          const active = idx === safeTableIdx;
          const label = tablePickerLabels[idx] || `Table ${idx + 1}`;
          return (
            <button
              key={`${t.sourceKind ?? "t"}-${t.citedIndex ?? idx}-${idx}`}
              type="button"
              aria-pressed={active}
              data-testid={`${testIdPrefix}-table-pick-${idx}`}
              onClick={() => {
                selectTableIndex(idx);
                setMoreTablesOpen(false);
              }}
              className={cn(
                "inline-flex max-w-[340px] items-baseline gap-1.5 border-b-2 pb-1 text-[12px] transition-colors cursor-pointer",
                active
                  ? "border-fg font-medium text-fg"
                  : "border-transparent font-normal text-muted hover:text-fg",
              )}
            >
              <span className="truncate" title={label}>{label}</span>
              <span className="num shrink-0 text-[11px] text-faint tabular-nums">{t.rows.length}</span>
            </button>
          );
        })}
        {overflowIndices.length > 0 && (
          <div ref={moreTablesRef} className="relative">
            <button
              type="button"
              aria-haspopup="menu"
              aria-expanded={moreTablesOpen}
              data-testid={`${testIdPrefix}-more-tables-btn`}
              onClick={() => setMoreTablesOpen((v) => !v)}
              className={cn(
                "inline-flex max-w-[240px] items-center gap-1 border-b-2 pb-1 text-[12px] transition-colors cursor-pointer",
                activeInOverflow
                  ? "border-fg font-medium text-fg"
                  : "border-transparent font-normal text-muted hover:text-fg",
              )}
            >
              <span className="truncate">
                {activeOverflowLabel ? `${activeOverflowLabel}` : `More tables (${overflowIndices.length})`}
              </span>
              <ChevronDown className="size-3 shrink-0 text-faint" aria-hidden />
            </button>
            {moreTablesOpen && (
              <div
                role="menu"
                data-testid={`${testIdPrefix}-more-tables-menu`}
                className="absolute left-0 z-30 mt-1 flex max-h-64 w-64 flex-col gap-0.5 overflow-y-auto rounded-xl border border-border bg-raised p-1 shadow-pop"
              >
                {overflowIndices.map((idx) => {
                  const t = tables[idx];
                  const active = idx === safeTableIdx;
                  const label = tablePickerLabels[idx] || `Table ${idx + 1}`;
                  return (
                    <button
                      key={`${t.sourceKind ?? "t"}-${t.citedIndex ?? idx}-${idx}`}
                      type="button"
                      role="menuitemradio"
                      aria-checked={active}
                      data-testid={`${testIdPrefix}-table-pick-${idx}`}
                      onClick={() => {
                        selectTableIndex(idx);
                        setMoreTablesOpen(false);
                      }}
                      className={cn(
                        "flex w-full items-center justify-between gap-2 rounded-lg px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer",
                        active ? "bg-surface-2 font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg",
                      )}
                    >
                      <span className="min-w-0 truncate">{label}</span>
                      <span className="num shrink-0 text-[11px] text-faint tabular-nums">{t.rows.length}</span>
                    </button>
                  );
                })}
              </div>
            )}
          </div>
        )}
      </div>
    );
  };

  const renderCardFieldValue = (col: string, raw: string | number | null, colIdx: number) => {
    const cleanVal =
      raw == null || raw === ""
        ? ""
        : isIdColumn(col) || isNonMetricColumn(col)
          ? stripMarkdownEmphasis(cellText(String(raw)))
          : stripMarkdownEmphasis(formatCellValue(raw, col, { monthOnly: monthStartCols[colIdx] }));
    if (!cleanVal) return "-";
    if (isIdColumn(col) && isRecordNumber(cleanVal)) {
      return <RecordCell value={cleanVal} kind={colLabel(col)} />;
    }
    return nameShown(colIdx, raw, cleanVal);
  };

  const visibleTableCards = showAllCards ? filteredAndSortedRows : filteredAndSortedRows.slice(0, INITIAL_CARDS);
  const hiddenTableCards = filteredAndSortedRows.length - visibleTableCards.length;

  const visibleEvidenceCards = showAllCards ? evidence : evidence.slice(0, INITIAL_CARDS);
  const hiddenEvidenceCards = evidence.length - visibleEvidenceCards.length;

  const visibleWorkCards = showAllCards ? workItems : workItems.slice(0, INITIAL_CARDS);
  const hiddenWorkCards = workItems.length - visibleWorkCards.length;

  return (
    <section
      data-testid="ask-display-switcher"
      aria-label="Response display options"
      className={cn(
        "min-w-0 max-w-full text-[13px] text-fg",
        !embedded && "rounded-xl border border-border/80 bg-bg p-3.5 shadow-2xs",
        className,
      )}
    >
      {/* Whisper-quiet hairline view switcher — hidden completely when pure prose */}
      {visibleFormats.length > 1 && (
        <div className="mb-3.5 flex flex-wrap items-center justify-between gap-2 border-b border-border/55">
          <div
            role="tablist"
            aria-label="Display format"
            className="-mb-px flex flex-wrap items-center gap-x-4 gap-y-1"
          >
            {visibleFormats.map((fmt) => {
              const active = resolvedView === fmt.id;
              const count = counts[fmt.id];
              return (
                <button
                  key={fmt.id}
                  type="button"
                  role="tab"
                  aria-selected={active}
                  data-testid={`display-tab-${fmt.id}`}
                  onClick={() => setView(fmt.id)}
                  className={cn(
                    "inline-flex items-baseline gap-1.5 border-b-[1.5px] pb-2 text-[15px] transition-colors motion-reduce:transition-none cursor-pointer",
                    active
                      ? "border-fg font-medium text-fg"
                      : "border-transparent font-normal text-muted hover:text-fg",
                  )}
                >
                  <span>{fmt.label}</span>
                  {typeof count === "number" && count > 0 && (
                    <span className={cn("num text-[13px] tabular-nums", active ? "text-muted" : "text-faint")}>{count}</span>
                  )}
                </button>
              );
            })}
          </div>
        </div>
      )}

      {/* View body */}
      <div className="transition-opacity duration-150 motion-reduce:transition-none" data-testid={`display-panel-${resolvedView}`}>
        {resolvedView === "brief" && (
          briefContent !== undefined ? (
            briefContent
          ) : (
            <div className="space-y-3">
              {narrative ? (
                <div className="whitespace-pre-wrap leading-6 text-fg">{narrative}</div>
              ) : table ? (
                <p className="text-[12.5px] text-muted">
                  Showing summary of {plural(table.rows.length, "row")} across {plural(table.columns.length, "field")}.
                </p>
              ) : (
                <p className="text-[12.5px] text-muted">No summary text available yet.</p>
              )}
              {facts.length > 0 && (
                <ul className="space-y-1.5 border-t border-border pt-2.5 text-[12.5px]">
                  {facts.slice(0, 5).map((fact, idx) => (
                    <li key={idx} className="flex items-start justify-between gap-3">
                      <span className="text-fg">{fact.text}</span>
                      {fact.sources[0]?.label && (
                        <span className="shrink-0 text-[11px] text-muted">
                          {fact.sources[0].label}
                        </span>
                      )}
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )
        )}

        {resolvedView === "table" && (
          <div className="space-y-3">
            {!table ? (
              <p className="text-[12.5px] text-muted">No tabular rows in this response.</p>
            ) : (
              <>
                {renderTablePicker("table")}
                {table && conditionsClause(table.said) && (
                  <p className="text-[12px] leading-5 text-muted" data-testid="table-conditions">{sentence(conditionsClause(table.said))}</p>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 rounded-lg border border-border/70 bg-surface/60 px-2.5 py-1">
                    <Search className="size-3.5 text-muted" aria-hidden />
                    <input
                      type="text"
                      data-testid="display-table-filter"
                      aria-label="Filter table rows"
                      placeholder="Filter rows"
                      value={tableFilter}
                      onChange={(e) => setTableFilter(e.target.value)}
                      className="w-52 bg-transparent text-[12px] text-fg placeholder:text-faint outline-none"
                    />
                    {tableFilter && (
                      <button
                        type="button"
                        aria-label="Clear filter"
                        onClick={() => setTableFilter("")}
                        className="rounded-sm p-0.5 text-muted hover:text-fg cursor-pointer"
                      >
                        <X className="size-3" aria-hidden />
                      </button>
                    )}
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="num text-[11.5px] text-muted tabular-nums">
                      {filteredAndSortedRows.length} of {plural(table.rows.length, "row")}
                    </span>
                    <button
                      type="button"
                      data-testid="copy-csv-btn"
                      onClick={handleCopyCsv}
                      className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[11.5px] text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer"
                    >
                      {copiedCsv ? <Check className="size-3 text-accent" aria-hidden /> : <Copy className="size-3" aria-hidden />}
                      <span>{copiedCsv ? "Copied CSV" : "Copy CSV"}</span>
                    </button>
                    <button
                      type="button"
                      data-testid="download-csv-btn"
                      onClick={handleDownloadCsv}
                      className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[11.5px] text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer"
                    >
                      <Download className="size-3" aria-hidden />
                      <span>CSV</span>
                    </button>
                  </div>
                </div>
                <div className="answer-table-scroll max-w-full overflow-x-auto" data-testid="display-table-scroll">
                  <table className="w-full border-separate border-spacing-0 text-left text-[15px] leading-[1.5] tabular-nums">
                    <thead>
                      <tr className="text-[13.5px] font-semibold text-ink-2">
                        {table.columns.map((col, idx) => {
                          const sorted = sortCol === idx;
                          return (
                            <th
                              key={`${col}-${idx}`}
                              scope="col"
                              className={cn(
                                "border-b border-border px-3 py-2.5 align-bottom last:pr-0",
                                colLabel(stripMarkdownEmphasis(col)).length > 14 ? "min-w-[9ch] whitespace-normal" : "whitespace-nowrap",
                                idx === 0 && STICKY_FIRST,
                                numericCols[idx] && "text-right",
                              )}
                            >
                              <button
                                type="button"
                                data-testid={`sort-col-${idx}`}
                                onClick={() => toggleSort(idx)}
                                className={cn(
                                  "inline-flex items-center gap-1 font-semibold text-ink-2 hover:text-fg cursor-pointer",
                                  numericCols[idx] && "ml-auto justify-end",
                                )}
                              >
                                <span>{colLabel(stripMarkdownEmphasis(col))}</span>
                                {sorted &&
                                  (sortDir === "asc" ? (
                                    <ArrowUp className="size-3 text-accent" aria-hidden />
                                  ) : (
                                    <ArrowDown className="size-3 text-accent" aria-hidden />
                                  ))}
                              </button>
                            </th>
                          );
                        })}
                      </tr>
                    </thead>
                    <tbody className="[&>tr:not(:last-child)>td]:border-b [&>tr>td]:border-border/55">
                      {filteredAndSortedRows.length === 0 ? (
                        <tr>
                          <td
                            colSpan={table.columns.length}
                            className="px-3 py-5 text-center text-[12.5px] text-muted"
                          >
                            <span>No rows match the current filter.</span>
                            {tableFilter && (
                              <button
                                type="button"
                                onClick={() => setTableFilter("")}
                                className="ml-2 font-medium text-accent hover:underline cursor-pointer"
                              >
                                Clear filter
                              </button>
                            )}
                          </td>
                        </tr>
                      ) : (
                        filteredAndSortedRows.map((row, ri) => (
                          <tr key={ri} className="transition-colors hover:bg-hover/40">
                            {table.columns.map((col, ci) => {
                              const raw = row[ci];
                              const display =
                                raw === null || raw === undefined
                                  ? ""
                                  : isIdColumn(col) || isNonMetricColumn(col)
                                    ? stripMarkdownEmphasis(cellText(String(raw)))
                                    : stripMarkdownEmphasis(formatCellValue(raw, col, { monthOnly: monthStartCols[ci] }));
                              const isLongProse = !numericCols[ci] && !isIdColumn(col) && display.length > 28;
                              return (
                                <td
                                  key={`${col}-${ci}`}
                                  className={cn(
                                    "px-3 py-2.5 align-top last:pr-0 num",
                                    ci === 0 && STICKY_FIRST,
                                    numericCols[ci] && "text-right whitespace-nowrap tabular-nums",
                                    // text wraps (a long cell inside a readable width), so the table fits the
                                    // width it has; only a short number or code stays on one line
                                    !numericCols[ci] && (isLongProse ? "min-w-[160px] max-w-[320px] whitespace-normal" : display.length <= 16 ? "whitespace-nowrap" : "min-w-[9ch] whitespace-normal"),
                                  )}
                                >
                                  {isIdColumn(col) && display ? (
                                    <RecordCell value={display} kind={colLabel(col)} />
                                  ) : !display && ci === 0 && groupedRows ? (
                                    // a group with no value says so ("No department"), never a blank row
                                    <span className="text-muted">No {colLabel(stripMarkdownEmphasis(col)).toLowerCase()}</span>
                                  ) : (
                                    nameShown(ci, raw, display) || "-"
                                  )}
                                </td>
                              );
                            })}
                          </tr>
                        ))
                      )}
                    </tbody>
                  </table>
                </div>
              </>
            )}
          </div>
        )}

        {resolvedView === "chart" && (
          <div className="space-y-3">
            {!activeChart ? (
              <p className="text-[12.5px] text-muted">
                No numeric columns available to plot from this response.
              </p>
            ) : (
              <>
                {serverCharts.length > 1 && (
                  <div
                    role="group"
                    aria-label="Select chart"
                    data-testid="chart-picker"
                    className="flex flex-wrap items-center gap-x-4 gap-y-1 border-b border-border/50 pb-1.5"
                  >
                    {serverCharts.map((ch, idx) => {
                      const active = idx === safeChartIdx;
                      return (
                        <button
                          key={`${ch.title || "chart"}-${idx}`}
                          type="button"
                          aria-pressed={active}
                          data-testid={`chart-pick-${idx}`}
                          onClick={() => {
                            setActiveChartIdx(idx);
                            setChartKindOverride(null);
                          }}
                          className={cn(
                            "inline-flex max-w-[220px] items-baseline border-b-2 pb-1 text-[12px] transition-colors cursor-pointer",
                            active
                              ? "border-fg font-medium text-fg"
                              : "border-transparent font-normal text-muted hover:text-fg",
                          )}
                        >
                          <span className="truncate">{ch.title || `Chart ${idx + 1}`}</span>
                        </button>
                      );
                    })}
                  </div>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  {(() => {
                    const chartHeading = formatChartTitle(
                      activeChart.title,
                      activeChart.series?.[0]?.name,
                      activeChart.x,
                    );
                    const finding = chartFinding(activeChart);
                    return (
                      <div className="min-w-0">
                        <p
                          data-testid="chart-heading"
                          title={activeChart.title && activeChart.title !== chartHeading ? activeChart.title : undefined}
                          className="truncate text-[13px] font-medium text-fg"
                        >
                          {finding ?? chartHeading}
                        </p>
                        {finding && <p className="truncate text-[12px] text-muted" data-testid="chart-subheading">{chartHeading}</p>}
                      </div>
                    );
                  })()}
                  <div ref={chartMenuRef} className="flex flex-wrap items-center gap-1.5">
                    {serverCharts.length === 0 && table && chartMetricCols.length > 1 && (
                      <div className="relative" data-testid="chart-metric-selector">
                        <button
                          type="button"
                          aria-haspopup="menu"
                          aria-expanded={chartMetricMenuOpen}
                          data-testid="chart-metric-trigger"
                          onClick={() => {
                            setChartMetricMenuOpen((v) => !v);
                            setChartKindMenuOpen(false);
                          }}
                          className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[12px] text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer"
                        >
                          <span className="max-w-[140px] truncate">
                            {activeMetricCol != null
                              ? colLabel(stripMarkdownEmphasis(table.columns[activeMetricCol]))
                              : "Metric"}
                          </span>
                          <ChevronDown className="size-3 shrink-0 text-faint" aria-hidden />
                        </button>
                        {chartMetricMenuOpen && (
                          <div
                            role="menu"
                            aria-label="Chart metric"
                            className="absolute right-0 z-30 mt-1 flex w-48 flex-col gap-0.5 rounded-xl border border-border bg-raised p-1 shadow-pop"
                          >
                            {chartMetricCols.slice(0, 6).map((ci) => {
                              const selected = activeMetricCol === ci;
                              return (
                                <button
                                  key={table.columns[ci]}
                                  type="button"
                                  role="menuitemradio"
                                  aria-checked={selected}
                                  data-testid={`chart-metric-${ci}`}
                                  onClick={() => {
                                    setChartMetricCol(ci);
                                    setChartMetricMenuOpen(false);
                                  }}
                                  className={cn(
                                    "flex w-full items-center justify-between gap-2 rounded-md px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer",
                                    selected ? "bg-surface font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg",
                                  )}
                                >
                                  <span className="truncate">{colLabel(stripMarkdownEmphasis(table.columns[ci]))}</span>
                                  {selected && <Check className="size-3 shrink-0 text-accent" aria-hidden />}
                                </button>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    )}
                    {(<div className="relative">
                      <button
                        type="button"
                        aria-haspopup="menu"
                        aria-expanded={chartKindMenuOpen}
                        aria-label="Chart type"
                        data-testid="chart-type-trigger"
                        onClick={() => {
                          setChartKindMenuOpen((v) => !v);
                          setChartMetricMenuOpen(false);
                        }}
                        className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[12px] font-medium text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer"
                      >
                        <span>{CHART_KIND_LABEL[effectiveChartKind]}</span>
                        <ChevronDown className="size-3 shrink-0 text-faint" aria-hidden />
                      </button>
                      {chartKindMenuOpen && (
                        <div
                          role="menu"
                          aria-label="Chart type"
                          data-testid="chart-type-menu"
                          className="absolute right-0 z-30 mt-1 flex w-44 flex-col gap-0.5 rounded-xl border border-border bg-raised p-1 shadow-pop"
                        >
                          {availableChartKinds.map((opt) => {
                            const selected = effectiveChartKind === opt.id;
                            return (
                              <button
                                key={opt.id}
                                type="button"
                                role="menuitemradio"
                                aria-checked={selected}
                                data-testid={`chart-kind-${opt.id}`}
                                onClick={() => {
                                  setChartKindOverride(opt.id);
                                  setChartKindMenuOpen(false);
                                }}
                                className={cn(
                                  "flex w-full items-center justify-between gap-2 rounded-md px-2.5 py-1.5 text-left text-[12px] transition-colors cursor-pointer",
                                  selected ? "bg-surface font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg",
                                )}
                              >
                                <span>{opt.label}</span>
                                {selected && <Check className="size-3 shrink-0 text-accent" aria-hidden />}
                              </button>
                            );
                          })}
                        </div>
                      )}
                    </div>)}
                  </div>
                </div>
                <ChartView chart={activeChart} peakExplained={chartFinding(activeChart) !== null} />
                {((serverCharts.length === 0 && chartMetricCols.length > 6) ||
                  (typeof activeChart.rows === "number" &&
                    typeof activeChart.shown === "number" &&
                    activeChart.rows > activeChart.shown)) && (
                  <p className="text-[11.5px] text-muted" data-testid="chart-cap-note">
                    {[
                      typeof activeChart.rows === "number" &&
                      typeof activeChart.shown === "number" &&
                      activeChart.rows > activeChart.shown
                        ? `Showing top ${activeChart.shown} of ${activeChart.rows} rows`
                        : null,
                      serverCharts.length === 0 && chartMetricCols.length > 6
                        ? `+${chartMetricCols.length - 6} more numeric columns available in Table`
                        : null,
                    ]
                      .filter(Boolean)
                      .join(" · ")}
                  </p>
                )}
              </>
            )}
          </div>
        )}

        {resolvedView === "cards" && (
          <div className="space-y-3">
            <AnswerStateCards cards={answer?.state_cards} />
            {hasTableRows && table ? (
              <>
                {renderTablePicker("cards")}
                {table && conditionsClause(table.said) && (
                  <p className="text-[12px] leading-5 text-muted" data-testid="cards-conditions">{sentence(conditionsClause(table.said))}</p>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 rounded-md border border-border bg-surface px-2 py-1">
                    <Search className="size-3.5 text-muted" aria-hidden />
                    <input
                      type="text"
                      data-testid="display-cards-filter"
                      aria-label="Filter cards"
                      placeholder="Filter cards"
                      value={tableFilter}
                      onChange={(e) => setTableFilter(e.target.value)}
                      className="w-52 bg-transparent text-[12px] text-fg placeholder:text-faint outline-none"
                    />
                    {tableFilter && (
                      <button
                        type="button"
                        aria-label="Clear card filter"
                        data-testid="cards-clear-filter-icon"
                        onClick={() => setTableFilter("")}
                        className="rounded-sm p-0.5 text-muted hover:text-fg cursor-pointer"
                      >
                        <X className="size-3" aria-hidden />
                      </button>
                    )}
                  </div>
                  <span className="num text-[11.5px] text-muted tabular-nums" data-testid="cards-count-summary">
                    {filteredAndSortedRows.length === table.rows.length
                      ? plural(table.rows.length, "card")
                      : `${filteredAndSortedRows.length} of ${plural(table.rows.length, "card")}`}
                  </span>
                </div>

                {filteredAndSortedRows.length === 0 ? (
                  <div className="rounded-lg border border-border/80 bg-surface/40 px-3.5 py-4 text-center text-[12.5px] text-muted">
                    <span>No cards match &ldquo;{tableFilter}&rdquo;.</span>
                    <button
                      type="button"
                      data-testid="cards-clear-filter"
                      onClick={() => setTableFilter("")}
                      className="ml-2 font-medium text-accent hover:underline cursor-pointer"
                    >
                      Clear filter
                    </button>
                  </div>
                ) : (
                  <>
                    <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                      {visibleTableCards.map((row, idx) => {
                        const found = findRowRecordTarget(table, row, subjects);
                        // a number the shell found no record for opens nothing: the card is not a link
                        const rowTarget = found?.kind === "number" && isUnmatched(found.value) ? null : found;
                        const isExpanded = Boolean(expandedCards[idx]);
                        const shownCols = isExpanded ? [...cardColumns, ...hiddenCardColumns] : cardColumns;
                        const canClickCard = Boolean(rowTarget || hiddenCardColumns.length > 0);
                        const handleInspectRow = () => {
                          if (!rowTarget) return;
                          if (rowTarget.kind === "subject") {
                            openRecord(rowTarget.objectId, safeHref(rowTarget.openUrl));
                          } else {
                            openRecordByNumber(rowTarget.value, rowTarget.colKind);
                          }
                        };
                        const handleCardSurfaceClick = (e: React.MouseEvent<HTMLElement>) => {
                          const targetEl = e.target as HTMLElement | null;
                          if (targetEl?.closest("button, a, input")) return;
                          if (rowTarget) {
                            handleInspectRow();
                          } else if (hiddenCardColumns.length > 0) {
                            setExpandedCards((prev) => ({ ...prev, [idx]: !prev[idx] }));
                          }
                        };
                        return (
                          <article
                            key={idx}
                            data-testid={`display-card-${idx}`}
                            onClick={canClickCard ? handleCardSurfaceClick : undefined}
                            className={cn(
                              "group/card rounded-lg border border-border bg-surface/50 p-3 transition-colors",
                              canClickCard && "cursor-pointer hover:border-border-strong hover:bg-surface/80",
                            )}
                          >
                            <div className="mb-2 flex items-center justify-between gap-2">
                              <div className="min-w-0 truncate text-[13px] font-semibold text-fg">
                                {isIdColumn(table.columns[0]) && row[0] != null ? (
                                  <RecordCell
                                    value={stripMarkdownEmphasis(cellText(String(row[0])))}
                                    kind={colLabel(table.columns[0])}
                                  />
                                ) : isNonMetricColumn(table.columns[0]) && row[0] != null && String(row[0]).trim() !== "" ? (
                                  stripMarkdownEmphasis(cellText(String(row[0])))
                                ) : row[0] == null || String(row[0]).trim() === "" ? (
                                  // a row whose first value is empty says so ("No department"), never "Record 1"
                                  <span className="font-medium text-muted">No {colLabel(stripMarkdownEmphasis(table.columns[0])).toLowerCase()}</span>
                                ) : (
                                  stripMarkdownEmphasis(
                                    formatCellValue(row[0], table.columns[0], {
                                      monthOnly: monthStartCols[0],
                                    }),
                                  )
                                )}
                              </div>
                              {rowTarget && (
                                // the whole card opens the record; the word shows only on hover or focus
                                <button
                                  type="button"
                                  data-testid={`card-inspect-${idx}`}
                                  onClick={handleInspectRow}
                                  className="shrink-0 text-[11.5px] font-medium text-muted opacity-0 transition-opacity hover:text-fg focus-visible:opacity-100 group-hover/card:opacity-100 cursor-pointer"
                                >
                                  Open
                                </button>
                              )}
                            </div>
                            <dl className="grid grid-cols-2 gap-x-3 gap-y-1.5 text-[11.5px]">
                              {shownCols.map((colIdx) => {
                                const col = table.columns[colIdx];
                                return (
                                  <div key={`${col}-${colIdx}`} className="min-w-0">
                                    <dt className="truncate text-faint">{colLabel(stripMarkdownEmphasis(col))}</dt>
                                    <dd className="truncate font-medium text-fg num">
                                      {renderCardFieldValue(col, row[colIdx], colIdx)}
                                    </dd>
                                  </div>
                                );
                              })}
                            </dl>
                            {hiddenCardColumns.length > 0 && (
                              <button
                                type="button"
                                data-testid={`card-expand-${idx}`}
                                aria-expanded={isExpanded}
                                onClick={() => setExpandedCards((prev) => ({ ...prev, [idx]: !prev[idx] }))}
                                className="mt-2 inline-flex items-center gap-1 text-[11px] font-medium text-muted hover:text-fg cursor-pointer"
                              >
                                {isExpanded ? (
                                  <>
                                    <ChevronUp className="size-3" aria-hidden />
                                    <span>Show fewer fields</span>
                                  </>
                                ) : (
                                  <>
                                    <ChevronDown className="size-3" aria-hidden />
                                    <span>+{hiddenCardColumns.length} more {hiddenCardColumns.length === 1 ? "field" : "fields"}</span>
                                  </>
                                )}
                              </button>
                            )}
                          </article>
                        );
                      })}
                    </div>

                    {(hiddenTableCards > 0 || (showAllCards && filteredAndSortedRows.length > INITIAL_CARDS)) && (
                      <div className="flex items-center justify-between pt-1">
                        <button
                          type="button"
                          data-testid="cards-show-all"
                          onClick={() => setShowAllCards((v) => !v)}
                          className="inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover cursor-pointer"
                        >
                          <span>
                            {showAllCards
                              ? "Show fewer cards"
                              : `Show all ${filteredAndSortedRows.length} cards`}
                          </span>
                          {!showAllCards && (
                            <span className="num rounded-sm bg-surface px-1.5 py-px text-[11px] text-muted tabular-nums">
                              +{hiddenTableCards}
                            </span>
                          )}
                        </button>
                      </div>
                    )}
                  </>
                )}
              </>
            ) : fallbackCardKind === "work" ? (
              <>
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  {visibleWorkCards.map((wi, idx) => {
                    const isExt = Boolean(wi.openUrl && /^https:\/\//i.test(wi.openUrl));
                    const target = resolveInternalRecordTarget({ handle: "", open_url: wi.openUrl }, wi.openUrl ?? null, null);
                    return (
                      <article
                        key={wi.id}
                        data-testid={`display-card-${idx}`}
                        className="flex flex-col justify-between gap-2 rounded-lg border border-border bg-surface/50 p-3"
                      >
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center justify-between gap-1.5 text-[11px] text-muted">
                            <span className="rounded-sm border border-border/80 bg-bg px-1.5 py-px font-medium text-fg">
                              {wi.source || wi.groupTitle}
                            </span>
                            {wi.when && <span className="num tabular-nums">{formatCellValue(wi.when, "date")}</span>}
                          </div>
                          <p className="text-[12.5px] font-medium leading-snug text-fg">{wi.text}</p>
                          {wi.who && <p className="text-[11.5px] text-muted">{wi.who}</p>}
                        </div>
                        {wi.openUrl && (
                          <div className="flex items-center justify-end">
                            {isExt ? (
                              <a
                                href={wi.openUrl}
                                target="_blank"
                                rel="noopener noreferrer"
                                className="inline-flex items-center gap-1 text-[11.5px] font-medium text-accent hover:underline"
                              >
                                <span>Open</span>
                                <ExternalLink className="size-3" aria-hidden />
                              </a>
                            ) : target ? (
                              <button
                                type="button"
                                onClick={() => openRecord(target.handle, target.page)}
                                className="inline-flex items-center gap-1 text-[11.5px] font-medium text-accent hover:underline cursor-pointer"
                              >
                                <span>Inspect</span>
                                <ArrowUpRight className="size-3" aria-hidden />
                              </button>
                            ) : (
                              <Link
                                prefetch={false}
                                href={wi.openUrl}
                                className="inline-flex items-center gap-1 text-[11.5px] font-medium text-accent hover:underline"
                              >
                                <span>Open</span>
                                <ArrowUpRight className="size-3" aria-hidden />
                              </Link>
                            )}
                          </div>
                        )}
                      </article>
                    );
                  })}
                </div>
                {(hiddenWorkCards > 0 || (showAllCards && workItems.length > INITIAL_CARDS)) && (
                  <button
                    type="button"
                    data-testid="cards-show-all"
                    onClick={() => setShowAllCards((v) => !v)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                  >
                    <span>{showAllCards ? "Show fewer cards" : `Show all ${workItems.length} cards`}</span>
                  </button>
                )}
              </>
            ) : fallbackCardKind === "evidence" ? (
              <>
                <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                  {visibleEvidenceCards.map((item, idx) => {
                    const extHref =
                      safeHref(item.external_url) ?? (item.handle.startsWith("https://") ? safeHref(item.handle) : null);
                    const displayTitle = cleanEvidenceTitle(item);
                    const badge = groupLabelFor(item);
                    return (
                      <article
                        key={`${item.handle}-${idx}`}
                        data-testid={`display-card-${idx}`}
                        onClick={item.can_open === false ? undefined : (e) => {
                          if ((e.target as HTMLElement | null)?.closest("a, button")) return;
                          openEvidenceItem(item);
                        }}
                        className={cn("flex flex-col justify-between gap-2 rounded-lg border border-border bg-surface/50 p-3",
                          item.can_open !== false && "cursor-pointer transition-colors hover:border-border-strong hover:bg-surface/80")}
                      >
                        <div className="space-y-1">
                          <div className="flex flex-wrap items-center justify-between gap-1.5">
                            <span className="inline-flex items-center rounded-sm border border-border/80 bg-bg px-1.5 py-px text-[10.5px] font-medium text-muted">
                              {badge}
                            </span>
                            {item.when && (
                              <span className="num text-[11px] text-faint tabular-nums">
                                {formatCellValue(item.when, "date")}
                              </span>
                            )}
                          </div>
                          <div className="line-clamp-2 text-[13px] font-semibold leading-snug text-fg">
                            {displayTitle}
                          </div>
                          {item.who && <div className="truncate text-[11.5px] text-muted">{item.who}</div>}
                          {item.excerpt && (
                            <p className="line-clamp-2 text-[11.5px] leading-4 text-muted">
                              {item.excerpt}
                            </p>
                          )}
                        </div>
                        <div className="flex items-center justify-end gap-2 pt-0.5">
                          {item.can_open === false ? (
                            <span className="text-[11.5px] text-muted">{item.no_link}</span>
                          ) : extHref ? (
                            <a
                              href={extHref}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="inline-flex items-center gap-1 text-[11.5px] font-medium text-accent hover:underline"
                            >
                              <span>{item.external_label || "Open"}</span>
                              <ExternalLink className="size-3" aria-hidden />
                            </a>
                          ) : (
                            <button
                              type="button"
                              data-testid={`card-evidence-inspect-${idx}`}
                              onClick={() => openEvidenceItem(item)}
                              className="inline-flex items-center gap-1 text-[11.5px] font-medium text-accent hover:underline cursor-pointer"
                            >
                              <span>Inspect</span>
                              <ArrowUpRight className="size-3" aria-hidden />
                            </button>
                          )}
                        </div>
                      </article>
                    );
                  })}
                </div>
                {(hiddenEvidenceCards > 0 || (showAllCards && evidence.length > INITIAL_CARDS)) && (
                  <button
                    type="button"
                    data-testid="cards-show-all"
                    onClick={() => setShowAllCards((v) => !v)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-bg px-2.5 text-[12px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                  >
                    <span>{showAllCards ? "Show fewer cards" : `Show all ${evidence.length} cards`}</span>
                    {!showAllCards && (
                      <span className="num rounded-sm bg-surface px-1.5 py-px text-[11px] text-muted tabular-nums">
                        +{hiddenEvidenceCards}
                      </span>
                    )}
                  </button>
                )}
              </>
            ) : fallbackCardKind === "subjects" ? (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {subjects.map((sub, idx) => {
                  const safeSubHref = safeHref(sub.open_url);
                  return (
                    <div
                      key={sub.object_id}
                      data-testid={`display-card-${idx}`}
                      className="flex items-center justify-between gap-2 rounded-lg border border-border bg-surface/50 px-3 py-2 hover:border-border-strong hover:bg-hover"
                    >
                      <button
                        type="button"
                        onClick={() => openRecord(sub.object_id, safeSubHref)}
                        className="min-w-0 flex-1 text-left cursor-pointer"
                      >
                        <div className="truncate text-[12.5px] font-medium text-fg hover:text-accent">{sub.label}</div>
                        <div className="text-[11px] text-muted">{typeLabel(sub.type) || sub.type}</div>
                      </button>
                      {safeSubHref && (
                        <Link
                          prefetch={false}
                          href={safeSubHref}
                          title="Open full page"
                          aria-label={`Open full page for ${sub.label}`}
                          className="inline-flex size-6 shrink-0 items-center justify-center rounded-md text-muted hover:bg-bg hover:text-fg"
                        >
                          <ExternalLink className="size-3.5" aria-hidden />
                        </Link>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : null}
          </div>
        )}

        {resolvedView === "timeline" && (
          <div className="space-y-2.5">
            {timelineItems.length === 0 ? (
              <p className="text-[12.5px] text-muted">
                No dated milestones detected in this response.
              </p>
            ) : (
              <>
                <div className="flex items-center justify-between">
                  <span className="text-[12px] text-muted">
                    {plural(timelineItems.length, "dated event")}
                  </span>
                  <button
                    type="button"
                    data-testid="timeline-order-toggle"
                    onClick={() => setTimelineDesc((d) => !d)}
                    className="inline-flex h-6 items-center gap-1 rounded-sm border border-border bg-surface px-2 text-[11.5px] text-muted hover:text-fg cursor-pointer"
                  >
                    <span>{timelineDesc ? "Newest first" : "Earliest first"}</span>
                  </button>
                </div>
                <ol className="ml-1.5 space-y-3 border-l-2 border-border-strong pl-4">
                  {timelineItems.map((item) => {
                    const safeUrl = safeHref(item.openUrl);
                    const internalSheet =
                      !item.external && safeUrl
                        ? resolveInternalRecordTarget({ handle: item.handle ?? "", open_url: safeUrl }, safeUrl, null)
                        : null;
                    return (
                      <li
                        key={item.id}
                        data-testid={`timeline-item-${item.id}`}
                        className="relative rounded-lg border border-border/70 bg-surface/40 px-3 py-2 space-y-0.5"
                      >
                        <span
                          className="absolute -left-[22px] top-2.5 size-2.5 rounded-full border-2 border-accent bg-bg"
                          aria-hidden
                        />
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <span className="text-[11.5px] font-medium text-muted tabular-nums">
                            {formatCellValue(item.dateRaw, "date", { monthOnly: item.monthOnly })}
                          </span>
                          <div className="flex items-center gap-1.5">
                            {item.source && <span className="text-[11.5px] text-muted">{item.source}</span>}
                            {(() => {
                              // one "Open" for every event, whatever opens it (the system, the record beside, a page)
                              const cls = "inline-flex items-center gap-0.5 text-[11.5px] font-medium text-accent hover:underline cursor-pointer";
                              const inner = (<><span>Open</span><ArrowUpRight className="size-3" aria-hidden /></>);
                              const tid = `timeline-open-${item.id}`;
                              if (item.external && safeUrl) return <a href={safeUrl} target="_blank" rel="noopener noreferrer" data-testid={tid} className={cls}>{inner}</a>;
                              if (internalSheet) return <button type="button" data-testid={tid} onClick={() => openRecord(internalSheet.handle, internalSheet.page)} className={cls}>{inner}</button>;
                              if (safeUrl) return <Link prefetch={false} href={safeUrl} data-testid={tid} className={cls}>{inner}</Link>;
                              if (item.recordRef && !isUnmatched(item.recordRef.value)) return <button type="button" data-testid={tid} onClick={() => openRecordByNumber(item.recordRef!.value, item.recordRef!.kind)} className={cls}>{inner}</button>;
                              return null;
                            })()}
                          </div>
                        </div>
                        <div className="text-[12.5px] font-medium text-fg">
                          {item.external && safeUrl ? (
                            <a
                              href={safeUrl}
                              target="_blank"
                              rel="noopener noreferrer"
                              className="hover:text-accent hover:underline"
                            >
                              {item.title}
                            </a>
                          ) : internalSheet ? (
                            <button
                              type="button"
                              onClick={() => openRecord(internalSheet.handle, internalSheet.page)}
                              className="text-left hover:text-accent hover:underline cursor-pointer"
                            >
                              {item.title}
                            </button>
                          ) : safeUrl ? (
                            <Link prefetch={false} href={safeUrl} className="hover:text-accent hover:underline">
                              {item.title}
                            </Link>
                          ) : item.recordRef && !isUnmatched(item.recordRef.value) ? (
                            <button
                              type="button"
                              onClick={() => openRecordByNumber(item.recordRef!.value, item.recordRef!.kind)}
                              className="text-left hover:text-accent hover:underline cursor-pointer"
                            >
                              {item.title}
                            </button>
                          ) : (
                            item.title
                          )}
                        </div>
                        {item.detail && <div className="text-[11.5px] text-muted">{item.detail}</div>}
                      </li>
                    );
                  })}
                </ol>
              </>
            )}
          </div>
        )}

        {resolvedView === "evidence" && (
          <div className="space-y-4">
            {evidence.length > 0 && (
              <div className="space-y-2">
                <div className="text-[12.5px] font-medium text-fg">
                  Original sources
                </div>
                <EvidenceList items={evidence} />
              </div>
            )}
            {evidence.length === 0 && cleanTurnSteps.length > 0 && (
              <div className="space-y-2" data-testid="evidence-turn-steps">
                <div className="text-[12.5px] font-medium text-fg">
                  Steps checked on this turn
                </div>
                <ul className="space-y-1.5 rounded-xl border border-border/80 bg-surface/35 px-3.5 py-2.5 text-[12.5px] text-fg">
                  {cleanTurnSteps.map((step, i) => (
                    <li key={i} className="flex items-start gap-2">
                      <Check className="mt-0.5 size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                      <span className="min-w-0">{step}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {evidence.length === 0 && priorEv.length > 0 && (
              <div className="space-y-2" data-testid="evidence-prior-sources">
                <div className="text-[12.5px] font-medium text-fg">
                  Based on earlier sources in this conversation
                </div>
                <EvidenceList items={priorEv} />
              </div>
            )}
            {subjects.length > 0 && (
              <div className="space-y-2">
                <div className="text-[12.5px] font-medium text-fg">
                  Records referenced
                </div>
                <div className="flex flex-wrap gap-1.5">
                  {subjects.map((sub) => {
                    const safeSubHref = safeHref(sub.open_url);
                    return (
                      <span
                        key={sub.object_id}
                        className="inline-flex items-center overflow-hidden rounded-md border border-border bg-surface/60 text-[12px] font-medium text-fg"
                      >
                        <button
                          type="button"
                          onClick={() => openRecord(sub.object_id, safeSubHref)}
                          className="inline-flex items-center gap-1.5 px-2.5 py-1 transition-colors hover:bg-hover hover:text-accent cursor-pointer"
                        >
                          <span>{sub.label}</span>
                          <span className="text-[11px] font-normal text-muted">{typeLabel(sub.type) || sub.type}</span>
                        </button>
                        {safeSubHref && (
                          <Link
                            prefetch={false}
                            href={safeSubHref}
                            title="Open full page"
                            aria-label={`Open full page for ${sub.label}`}
                            className="inline-flex items-center border-l border-border/70 px-1.5 py-1 text-muted hover:bg-hover hover:text-fg"
                          >
                            <ExternalLink className="size-3 shrink-0" aria-hidden />
                          </Link>
                        )}
                      </span>
                    );
                  })}
                </div>
              </div>
            )}
            {facts.length > 0 && (
              <div className="space-y-2">
                <div className="text-[12.5px] font-medium text-fg">
                  Chain of custody and cited claims
                </div>
                <div className="divide-y divide-border/70 rounded-xl border border-border/80 bg-surface/35">
                  {facts.map((fact, idx) => (
                    <div key={idx} className="space-y-2 px-3.5 py-2.5">
                      <div className="text-[13px] leading-5 text-fg">{fact.text}</div>
                      {fact.sources.length > 0 && (
                        <div className="flex flex-wrap items-center gap-2">
                          {fact.sources.map((src, si) => (
                            <span
                              key={si}
                              className="inline-flex items-center gap-1.5 rounded-md border border-border/80 bg-bg px-2 py-0.5 text-[11.5px]"
                            >
                              <SourceChip source={src} record={src.label || undefined} />
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  ))}
                </div>
              </div>
            )}
            {dataQueryTables.length > 0 && (
              <div className="space-y-2">
                <div className="text-[12.5px] font-medium text-fg">
                  Data reads
                </div>
                {dataQueryTables.map(({ ct, origIdx, searches }, idx) => {
                  const targetTableIdx = tables.findIndex((t) => t.citedIndex === origIdx);
                  const canInspectRows = (ct.rows?.length ?? 0) > 0 && targetTableIdx >= 0;
                  return (
                    <div
                      key={idx}
                      className="space-y-2 rounded-xl border border-border/80 bg-surface/35 p-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="text-[13px] font-medium text-fg" data-testid={`data-read-title-${idx}`}>
                          {searches > 0 ? `Searched across ${humanizeEvidenceTitle(ct.about).replace(/^./, (c) => c.toLowerCase())}` : humanizeEvidenceTitle(ct.about)}
                        </span>
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="num text-[11.5px] text-muted tabular-nums">
                            {searches > 1 ? `${searches} searches, ` : ""}
                            {plural(ct.records, searches > 0 ? "match" : "record", searches > 0 ? "matches" : undefined)}
                            {ct.as_of ? ` · as of ${cellText(ct.as_of)}` : ""}
                          </span>
                          {canInspectRows && (
                            <button
                              type="button"
                              data-testid={`inspect-query-rows-${idx}`}
                              onClick={() => {
                                selectTableIndex(targetTableIdx);
                                setTableFilter("");
                                setView("table");
                              }}
                              className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11px] font-medium text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                            >
                              <Table2 className="size-3" aria-hidden />
                              <span>Inspect rows</span>
                            </button>
                          )}
                        </div>
                      </div>
                      {conditionsClause(ct.work?.said) && (
                        <p className="text-[12px] leading-5 text-muted" data-testid="data-read-conditions">
                          {sentence(conditionsClause(ct.work?.said))}
                        </p>
                      )}
                    </div>
                  );
                })}
              </div>
            )}
            {!canShowEvidence && (
              <p className="text-[12.5px] text-muted">No attached source queries or citations.</p>
            )}
          </div>
        )}
      </div>

      {inspectingEvidence && (
        <EvidenceDrawer
          source={toEvidenceDrawerSource(inspectingEvidence)}
          open={true}
          onOpenChange={(open) => {
            if (!open) setInspectingEvidence(null);
          }}
        />
      )}
    </section>
  );
}
