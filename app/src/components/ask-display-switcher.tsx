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
  BarChart3,
  Check,
  ChevronDown,
  ChevronUp,
  Clock,
  Copy,
  Download,
  ExternalLink,
  FileText,
  LayoutGrid,
  LineChart,
  Search,
  ShieldCheck,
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
  isHiddenColumn,
  isIdColumn,
  isMonthStartColumn,
  isRecordNumber,
  openRecordByNumber,
} from "./answer-format";
import { isLookupMetadataTable } from "./ask-answer-helpers";
import { EvidenceDrawer, SourceChip } from "./source-chip";
import {
  cleanEvidenceTitle,
  deduplicateEvidence,
  EvidenceList,
  groupLabelFor,
  resolveInternalRecordTarget,
} from "./evidence-list";
import { exactRecordHref, extractRecordIdentity } from "./source-view-helpers";
import { AnswerStateCards } from "./answer-state-cards";
import { ChartView, type AskChart } from "./charts/chart-view";
import { chartToTable, fileName, toCsv } from "./charts/export";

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
  className?: string;
}

export interface NormalizedTable {
  title: string;
  columns: string[];
  rows: (string | number | null)[][];
  query?: string | null;
  asOf?: string | null;
  citedIndex?: number;
  sourceKind?: "prop" | "markdown" | "cited" | "chart";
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

function PieIcon({ className }: { className?: string }) {
  return (
    <svg
      viewBox="0 0 16 16"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.6}
      strokeLinecap="round"
      strokeLinejoin="round"
      className={className}
      aria-hidden
    >
      <path d="M8 2a6 6 0 1 0 6 6H8V2Z" />
      <path d="M10.5 2.4A5.5 5.5 0 0 1 13.6 5.5H10.5V2.4Z" />
    </svg>
  );
}

function ViewIcon({ id }: { id: AskDisplayFormatId }) {
  if (id === "table") return <Table2 className="size-3.5 shrink-0" aria-hidden />;
  if (id === "chart") return <BarChart3 className="size-3.5 shrink-0" aria-hidden />;
  if (id === "cards") return <LayoutGrid className="size-3.5 shrink-0" aria-hidden />;
  if (id === "timeline") return <Clock className="size-3.5 shrink-0" aria-hidden />;
  if (id === "evidence") return <ShieldCheck className="size-3.5 shrink-0" aria-hidden />;
  return <FileText className="size-3.5 shrink-0" aria-hidden />;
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
  return scrubbed;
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
  if (/^\d{4}-\d{2}-\d{2}/.test(text) || MONTH_YEAR_RE.test(text)) {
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
  const mdTables = answer?.direct_answer
    ? splitTables(answer.direct_answer).filter(
        (b): b is Extract<ReturnType<typeof splitTables>[number], { kind: "table" }> =>
          b.kind === "table" && b.head.length > 0 && b.rows.length > 0,
      )
    : [];
  mdTables.forEach((mdTable, idx) => {
    const clean = stripHiddenColumns(mdTable.head, mdTable.rows);
    out.push({
      title: idx === 0 ? (propTitle || (mdTables.length > 1 ? "Summary table 1" : "Results")) : `Summary table ${idx + 1}`,
      columns: clean.columns,
      rows: clean.rows,
      sourceKind: "markdown",
    });
  });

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
    out.push({
      title:
        out.length === 0
          ? (propTitle || cited.about || "Results")
          : (label || `Table ${out.length + 1}`),
      columns: clean.columns,
      rows: clean.rows,
      query: cited.query,
      asOf: cited.as_of,
      citedIndex: idx,
      sourceKind: "cited",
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
    const hasNum = table.rows.some((r) => parseNumeric(r[c]) !== null);
    if (hasNum && !isIdColumn(table.columns[c])) numericIndices.push(c);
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

/** The figure a chart of these rows shows by default: the first numeric column that is not a row ordinal. */
export function defaultMetricColumn(table: NormalizedTable, numericIndices: number[]): number {
  return numericIndices.find((c) => !isRowOrdinal(table, c)) ?? numericIndices[0];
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

export function deriveChart(
  table: NormalizedTable | null,
  kind: "bar" | "line" | "pie",
  metricColIndex?: number | null,
): AskChart | null {
  if (!table || table.columns.length < 2 || table.rows.length < 2) return null;
  if (isLookupMetadataTable(table.columns, table.title)) return null;
  const numericIndices = getChartableNumericColumns(table);
  if (numericIndices.length === 0) return null;
  const textCols = table.columns.map((_, i) => i).filter((i) => !numericIndices.includes(i));
  // name the bars by a column with one value per row (a customer), not one that repeats (a currency)
  const distinct = (i: number) =>
    new Set(table.rows.map((r) => stripMarkdownEmphasis(String(r[i] ?? "")).toLowerCase())).size === table.rows.length;
  // and by a name before a code (12-01: bars read "NIUB01" where the rows also held "Three Ships")
  const codeHead = (i: number) =>
    isIdColumn(table.columns[i]) || /\b(?:code|id|no\.?|number|#)$/i.test(colLabel(table.columns[i]).trim());
  let labelIdx = textCols.find((i) => distinct(i) && !codeHead(i)) ?? textCols.find(distinct) ?? textCols[0] ?? -1;
  if (labelIdx === -1) labelIdx = 0;

  // Plot one chosen numeric metric so incompatible Y-axis scales (e.g. Days late vs Total $) never share a Y-axis.
  const chosenIdx =
    metricColIndex != null && numericIndices.includes(metricColIndex)
      ? metricColIndex
      : defaultMetricColumn(table, numericIndices);
  const sliced = table.rows.slice(0, 20);
  const rawLabels = sliced.map((r, i) => {
    const clean = r[labelIdx] == null ? "" : stripMarkdownEmphasis(String(r[labelIdx]));
    return String(cellText(clean || `Row ${i + 1}`) || `Row ${i + 1}`);
  });
  const rawCells = sliced.map((r) => r[chosenIdx]);
  const rawValues = rawCells.map((cell) => parseNumeric(cell));

  // Filter out incompatible summary/metadata rows (e.g. "Change from Oct 2026: +29.0%",
  // "Invoices, Nov 2026: 278") when a table mixes them with primary magnitude rows.
  const unitKinds = classifyRowUnitKinds(rawLabels, rawCells, rawValues, table.columns[chosenIdx]);
  const primaryCount = unitKinds.filter((k, i) => k === "primary" && rawValues[i] != null).length;
  const hasMetadataRows = unitKinds.some((k) => k !== "primary");

  let filteredLabels = rawLabels;
  let filteredValues: (number | null)[] = rawValues;
  let filteredSummary = false;
  if (hasMetadataRows && primaryCount >= 2) {
    filteredLabels = [];
    filteredValues = [];
    for (let i = 0; i < rawLabels.length; i++) {
      if (unitKinds[i] === "primary" && rawValues[i] != null) {
        filteredLabels.push(rawLabels[i]);
        filteredValues.push(rawValues[i]);
      }
    }
    filteredSummary = true;
  } else if (hasMetadataRows && primaryCount > 0) {
    return null;
  }

  // Normalize duplicate-case category labels (e.g. "ACTIVE" + "Active") by combining case-only duplicates.
  const exactSet = new Set(filteredLabels);
  const lowerSet = new Set(filteredLabels.map((l) => l.toLowerCase()));
  let labels = filteredLabels;
  let values: (number | null)[] = filteredValues;
  if (lowerSet.size < exactSet.size) {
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

  const series = [
    {
      name: colLabel(stripMarkdownEmphasis(table.columns[chosenIdx])),
      values,
    },
  ];

  return {
    kind,
    title: table.title,
    x: table.columns[labelIdx],
    labels,
    series,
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

function extractTimeline(
  answer: Answer | undefined,
  table: NormalizedTable | null,
  evidence: EvidenceItem[],
  workItems: FlatWorkItem[],
): TimelineEntry[] {
  const entries: TimelineEntry[] = [];
  const seen = new Set<string>();
  const pushUnique = (entry: TimelineEntry) => {
    const key = `${(entry.handle || entry.title).toLowerCase()}::${entry.sortMs}`;
    if (seen.has(key)) return;
    seen.add(key);
    entries.push(entry);
  };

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
              : `${colLabel(stripMarkdownEmphasis(col))}: ${stripMarkdownEmphasis(formatCellValue(row[ci], col))}`,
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
    const openUrl = ext ?? safeHref(item.open_url) ?? safeHref(fallbackExact) ?? null;
    const detailParts = [item.who, item.excerpt].filter((v): v is string => Boolean(v && v.trim()));
    pushUnique({
      id: `evidence-${ei}`,
      dateRaw: extracted,
      sortMs: ms,
      title: cleanEvidenceTitle(item),
      detail: detailParts.join(" · "),
      source: groupLabelFor(item),
      openUrl,
      handle: item.handle,
      external: Boolean(ext),
    });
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

function normalizeServerChartKind(kind: AskChart["kind"]): "bar" | "line" | "pie" {
  const k = String(kind ?? "").toLowerCase();
  if (k === "line" || k === "area") return "line";
  if (k === "pie" || k === "donut") return "pie";
  return "bar";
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
  hideBriefExportActions = false,
  className,
}: AskDisplaySwitcherProps) {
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
  const [chartKindOverride, setChartKindOverride] = React.useState<"bar" | "line" | "pie" | null>(null);
  const [chartMetricCol, setChartMetricCol] = React.useState<number | null>(null);
  const [timelineDesc, setTimelineDesc] = React.useState(false);
  const [copiedCsv, setCopiedCsv] = React.useState(false);
  const [showAllCards, setShowAllCards] = React.useState(false);
  const [expandedCards, setExpandedCards] = React.useState<Record<number, boolean>>({});
  const [inspectingEvidence, setInspectingEvidence] = React.useState<EvidenceItem | null>(null);

  const dataResetKey = answer ? (answer.answer_id ?? answer) : null;
  React.useEffect(() => {
    setActiveTableIdx(0);
    setActiveChartIdx(0);
    setChartKindOverride(null);
    setChartMetricCol(null);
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
  const dataQueryTables = React.useMemo(
    () =>
      (evidence.length > 0
        ? citedTables.map((ct, origIdx) => ({ ct, origIdx })).filter(({ ct }) => !!ct.query || ct.about !== "mail, Teams and documents")
        : citedTables.map((ct, origIdx) => ({ ct, origIdx }))),
    [citedTables, evidence.length],
  );

  const timelineItems = React.useMemo(() => {
    const items = extractTimeline(answer, table, evidence, workItems);
    return [...items].sort((a, b) =>
      timelineDesc ? b.sortMs - a.sortMs : a.sortMs - b.sortMs,
    );
  }, [answer, table, evidence, workItems, timelineDesc]);

  const serverCharts = answer?.charts ?? [];
  const safeChartIdx = serverCharts.length > 0 ? Math.min(activeChartIdx, serverCharts.length - 1) : 0;
  const baseServerChart = serverCharts[safeChartIdx] ?? null;
  const effectiveChartKind: "bar" | "line" | "pie" =
    chartKindOverride ?? (baseServerChart ? normalizeServerChartKind(baseServerChart.kind) : "bar");

  const activeChart: AskChart | null = React.useMemo(() => {
    if (baseServerChart) {
      if (chartKindOverride === null) return baseServerChart;
      return { ...baseServerChart, kind: chartKindOverride };
    }
    return deriveChart(table, effectiveChartKind, activeMetricCol);
  }, [activeMetricCol, baseServerChart, chartKindOverride, effectiveChartKind, table]);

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
      setTimeout(() => setCopiedCsv(false), 1800);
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

  const canShowTable = tables.length > 0;
  const canShowChart = Boolean(activeChart || serverCharts.length > 0);
  const canShowCards = totalCardCount > 0;
  const canShowTimeline = timelineItems.length > 0;
  const canShowEvidence =
    evidence.length > 0 || dataQueryTables.length > 0 || facts.length > 0 || subjects.length > 0;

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
    evidence: evidence.length > 0 ? evidence.length : (facts.length + dataQueryTables.length),
  };

  const embedded = briefContent !== undefined;

  const openEvidenceItem = (item: EvidenceItem) => {
    const ext = safeHref(item.external_url) ?? (item.handle.startsWith("https://") ? safeHref(item.handle) : null);
    if (ext) {
      window.open(ext, "_blank", "noopener,noreferrer");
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

  const renderTablePicker = (testIdPrefix: string) => {
    if (tables.length <= 1) return null;
    return (
      <div
        role="group"
        aria-label="Select table"
        data-testid={`${testIdPrefix}-table-picker`}
        className="flex flex-wrap items-center gap-1"
      >
        {tables.map((t, idx) => {
          const active = idx === safeTableIdx;
          const label = t.title && t.title !== "Results" ? t.title : `Table ${idx + 1}`;
          return (
            <button
              key={`${t.sourceKind ?? "t"}-${t.citedIndex ?? idx}-${idx}`}
              type="button"
              aria-pressed={active}
              data-testid={`${testIdPrefix}-table-pick-${idx}`}
              onClick={() => selectTableIndex(idx)}
              className={cn(
                "inline-flex h-6.5 max-w-[240px] items-center gap-1.5 rounded-md border px-2 text-[11.5px] transition-colors cursor-pointer",
                active
                  ? "border-border-strong bg-bg font-medium text-fg shadow-2xs"
                  : "border-transparent bg-surface/70 text-muted hover:text-fg",
              )}
            >
              <span className="truncate">{label}</span>
              <span className="num shrink-0 text-[10.5px] text-faint tabular-nums">{t.rows.length}</span>
            </button>
          );
        })}
      </div>
    );
  };

  const renderCardFieldValue = (col: string, raw: string | number | null, colIdx: number) => {
    const cleanVal =
      raw == null || raw === ""
        ? ""
        : isIdColumn(col)
          ? stripMarkdownEmphasis(cellText(String(raw)))
          : stripMarkdownEmphasis(formatCellValue(raw, col, { monthOnly: monthStartCols[colIdx] }));
    if (!cleanVal) return "-";
    if (isIdColumn(col) && isRecordNumber(cleanVal)) {
      return <RecordCell value={cleanVal} kind={colLabel(col)} />;
    }
    return cleanVal;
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
      {/* Header switcher bar */}
      {visibleFormats.length > 1 && (
        <div className={cn("mb-3 flex flex-wrap items-center justify-between gap-2", !embedded && "border-b border-border pb-2.5")}>
          <div
            role="tablist"
            aria-label="Display format"
            className="inline-flex flex-wrap items-center gap-0.5 rounded-lg border border-border/80 bg-surface/75 p-0.5"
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
                    "inline-flex h-7 items-center gap-1.5 rounded-[6px] border px-2.5 text-[12px] transition-colors motion-reduce:transition-none cursor-pointer",
                    active
                      ? "border-border bg-bg font-semibold text-fg shadow-xs"
                      : "border-transparent bg-transparent font-normal text-muted hover:text-fg",
                  )}
                >
                  <ViewIcon id={fmt.id} />
                  <span>{fmt.label}</span>
                  {typeof count === "number" && count > 0 && (
                    <span className={cn("num text-[11px] tabular-nums", active ? "text-muted" : "text-faint")}>{count}</span>
                  )}
                </button>
              );
            })}
          </div>

          {table && !(hideBriefExportActions && resolvedView === "brief") && (
            <div className="flex flex-wrap items-center gap-1">
              <button
                type="button"
                data-testid="copy-csv-btn"
                onClick={handleCopyCsv}
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11.5px] text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
              >
                {copiedCsv ? <Check className="size-3 text-accent" aria-hidden /> : <Copy className="size-3" aria-hidden />}
                <span>{copiedCsv ? "Copied CSV" : "Copy CSV"}</span>
              </button>
              <button
                type="button"
                data-testid="download-csv-btn"
                onClick={handleDownloadCsv}
                className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11.5px] text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
              >
                <Download className="size-3" aria-hidden />
                <span>CSV</span>
              </button>
            </div>
          )}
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
          <div className="space-y-2.5">
            {!table ? (
              <p className="text-[12.5px] text-muted">No tabular rows in this response.</p>
            ) : (
              <>
                {renderTablePicker("table")}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex items-center gap-1.5 rounded-md border border-border bg-surface px-2 py-1">
                    <Search className="size-3.5 text-muted" aria-hidden />
                    <input
                      type="text"
                      data-testid="display-table-filter"
                      aria-label="Filter table rows"
                      placeholder="Filter rows"
                      value={tableFilter}
                      onChange={(e) => setTableFilter(e.target.value)}
                      className="w-56 bg-transparent text-[12px] text-fg placeholder:text-faint outline-none"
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
                  <span className="num text-[11.5px] text-muted tabular-nums">
                    {filteredAndSortedRows.length} of {plural(table.rows.length, "row")}
                  </span>
                </div>
                <div className="overflow-x-auto rounded-xl border border-border/80 bg-bg">
                  <table className="w-full border-collapse text-left text-[12.5px]">
                    <thead className="border-b border-border bg-surface/60 text-[11.5px] font-medium text-muted">
                      <tr>
                        {table.columns.map((col, idx) => {
                          const sorted = sortCol === idx;
                          return (
                            <th
                              key={`${col}-${idx}`}
                              scope="col"
                              className={cn(
                                "px-3 py-2.5 whitespace-nowrap",
                                numericCols[idx] && "text-right",
                              )}
                            >
                              <button
                                type="button"
                                data-testid={`sort-col-${idx}`}
                                onClick={() => toggleSort(idx)}
                                className={cn(
                                  "inline-flex items-center gap-1 font-medium text-muted hover:text-fg cursor-pointer",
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
                    <tbody className="divide-y divide-border/70">
                      {filteredAndSortedRows.length === 0 ? (
                        <tr>
                          <td
                            colSpan={table.columns.length}
                            className="px-3 py-4 text-center text-[12px] text-muted"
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
                          <tr key={ri} className="even:bg-surface/25 hover:bg-hover/50">
                            {table.columns.map((col, ci) => {
                              const raw = row[ci];
                              const display =
                                raw === null || raw === undefined
                                  ? ""
                                  : isIdColumn(col)
                                    ? stripMarkdownEmphasis(cellText(String(raw)))
                                    : stripMarkdownEmphasis(formatCellValue(raw, col, { monthOnly: monthStartCols[ci] }));
                              return (
                                <td
                                  key={`${col}-${ci}`}
                                  className={cn(
                                    "px-3 py-2 whitespace-nowrap num",
                                    numericCols[ci] && "text-right tabular-nums",
                                  )}
                                >
                                  {isIdColumn(col) && display ? (
                                    <RecordCell value={display} kind={colLabel(col)} />
                                  ) : (
                                    display || "-"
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
                    className="flex flex-wrap items-center gap-1"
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
                            "inline-flex h-6.5 max-w-[240px] items-center rounded-md border px-2 text-[11.5px] transition-colors cursor-pointer",
                            active
                              ? "border-border-strong bg-bg font-medium text-fg shadow-2xs"
                              : "border-transparent bg-surface/70 text-muted hover:text-fg",
                          )}
                        >
                          <span className="truncate">{ch.title || `Chart ${idx + 1}`}</span>
                        </button>
                      );
                    })}
                  </div>
                )}
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-[12.5px] font-medium text-fg">{activeChart.title}</span>
                  <div className="flex flex-wrap items-center gap-2">
                    {serverCharts.length === 0 && table && chartMetricCols.length > 1 && (
                      <div
                        role="group"
                        aria-label="Chart metric"
                        data-testid="chart-metric-selector"
                        className="inline-flex flex-wrap items-center gap-0.5 rounded-md border border-border bg-surface p-0.5"
                      >
                        {chartMetricCols.slice(0, 4).map((ci) => {
                          const selected = activeMetricCol === ci;
                          return (
                            <button
                              key={table.columns[ci]}
                              type="button"
                              aria-pressed={selected}
                              data-testid={`chart-metric-${ci}`}
                              onClick={() => setChartMetricCol(ci)}
                              className={cn(
                                "inline-flex h-6 items-center rounded-sm px-2 text-[11.5px] whitespace-nowrap cursor-pointer",
                                selected ? "bg-bg font-medium text-fg shadow-2xs" : "text-muted hover:text-fg",
                              )}
                            >
                              {colLabel(stripMarkdownEmphasis(table.columns[ci]))}
                            </button>
                          );
                        })}
                      </div>
                    )}
                    <div
                      role="group"
                      aria-label="Chart type"
                      className="inline-flex items-center gap-0.5 rounded-md border border-border bg-surface p-0.5"
                    >
                      {(
                        [
                          { id: "bar", label: "Bar" },
                          { id: "line", label: "Line" },
                          { id: "pie", label: "Pie" },
                        ] as const
                      ).map((opt) => (
                        <button
                          key={opt.id}
                          type="button"
                          aria-pressed={effectiveChartKind === opt.id}
                          data-testid={`chart-kind-${opt.id}`}
                          onClick={() => setChartKindOverride(opt.id)}
                          className={cn(
                            "inline-flex h-6 items-center gap-1 rounded-sm px-2 text-[11.5px] cursor-pointer",
                            effectiveChartKind === opt.id
                              ? "bg-bg font-medium text-fg shadow-2xs"
                              : "text-muted hover:text-fg",
                          )}
                        >
                          {opt.id === "line" ? (
                            <LineChart className="size-3" aria-hidden />
                          ) : opt.id === "pie" ? (
                            <PieIcon className="size-3" />
                          ) : (
                            <BarChart3 className="size-3" aria-hidden />
                          )}
                          <span>{opt.label}</span>
                        </button>
                      ))}
                    </div>
                  </div>
                </div>
                <ChartView chart={activeChart} />
                {((serverCharts.length === 0 && chartMetricCols.length > 4) ||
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
                      serverCharts.length === 0 && chartMetricCols.length > 4
                        ? `+${chartMetricCols.length - 4} more numeric columns available in Table`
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
                        const rowTarget = findRowRecordTarget(table, row, subjects);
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
                              "rounded-lg border border-border bg-surface/50 p-3 transition-colors",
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
                                ) : (
                                  stripMarkdownEmphasis(
                                    formatCellValue(row[0] ?? `Record ${idx + 1}`, table.columns[0], {
                                      monthOnly: monthStartCols[0],
                                    }),
                                  )
                                )}
                              </div>
                              <div className="flex shrink-0 items-center gap-1.5">
                                {rowTarget && (
                                  <button
                                    type="button"
                                    data-testid={`card-inspect-${idx}`}
                                    onClick={handleInspectRow}
                                    className="inline-flex h-5.5 items-center gap-1 rounded-md border border-border bg-bg px-1.5 text-[11px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
                                  >
                                    <span>Inspect</span>
                                  </button>
                                )}
                                <span className="num text-[11px] text-faint tabular-nums">#{idx + 1}</span>
                              </div>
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
                        onClick={(e) => {
                          if ((e.target as HTMLElement | null)?.closest("a, button")) return;
                          openEvidenceItem(item);
                        }}
                        className="flex cursor-pointer flex-col justify-between gap-2 rounded-lg border border-border bg-surface/50 p-3 transition-colors hover:border-border-strong hover:bg-surface/80"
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
                          {extHref ? (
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
                          <span className="font-mono text-[11px] font-medium text-accent">
                            {formatCellValue(item.dateRaw, "date", { monthOnly: item.monthOnly })}
                          </span>
                          <div className="flex items-center gap-1.5">
                            {item.source && (
                              <span className="rounded-sm border border-border bg-bg px-1.5 py-0.5 text-[10.5px] text-muted">
                                {item.source}
                              </span>
                            )}
                            {item.external && safeUrl ? (
                              <a
                                href={safeUrl}
                                target="_blank"
                                rel="noopener noreferrer"
                                data-testid={`timeline-open-${item.id}`}
                                className="inline-flex items-center gap-0.5 text-[11px] font-medium text-accent hover:underline"
                              >
                                <span>Open</span>
                                <ExternalLink className="size-3" aria-hidden />
                              </a>
                            ) : internalSheet ? (
                              <button
                                type="button"
                                data-testid={`timeline-open-${item.id}`}
                                onClick={() => openRecord(internalSheet.handle, internalSheet.page)}
                                className="inline-flex items-center gap-0.5 text-[11px] font-medium text-accent hover:underline cursor-pointer"
                              >
                                <span>Inspect</span>
                                <ArrowUpRight className="size-3" aria-hidden />
                              </button>
                            ) : safeUrl ? (
                              <Link
                                href={safeUrl}
                                data-testid={`timeline-open-${item.id}`}
                                className="inline-flex items-center gap-0.5 text-[11px] font-medium text-accent hover:underline"
                              >
                                <span>Open</span>
                                <ArrowUpRight className="size-3" aria-hidden />
                              </Link>
                            ) : item.recordRef ? (
                              <button
                                type="button"
                                data-testid={`timeline-open-${item.id}`}
                                onClick={() => openRecordByNumber(item.recordRef!.value, item.recordRef!.kind)}
                                className="inline-flex items-center gap-0.5 text-[11px] font-medium text-accent hover:underline cursor-pointer"
                              >
                                <span>Inspect</span>
                                <ArrowUpRight className="size-3" aria-hidden />
                              </button>
                            ) : null}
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
                            <Link href={safeUrl} className="hover:text-accent hover:underline">
                              {item.title}
                            </Link>
                          ) : item.recordRef ? (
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
                <div className="text-[11px] font-semibold uppercase tracking-[0.04em] text-muted">
                  Original sources
                </div>
                <EvidenceList items={evidence} />
              </div>
            )}
            {subjects.length > 0 && (
              <div className="space-y-2">
                <div className="text-[11px] font-semibold uppercase tracking-[0.04em] text-muted">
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
                <div className="text-[11px] font-semibold uppercase tracking-[0.04em] text-muted">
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
                <div className="text-[11px] font-semibold uppercase tracking-[0.04em] text-muted">
                  Data reads
                </div>
                {dataQueryTables.map(({ ct, origIdx }, idx) => {
                  const targetTableIdx = tables.findIndex((t) => t.citedIndex === origIdx);
                  const canInspectRows = (ct.rows?.length ?? 0) > 0 && targetTableIdx >= 0;
                  return (
                    <div
                      key={idx}
                      className="space-y-2 rounded-xl border border-border/80 bg-surface/35 p-3"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="text-[13px] font-medium text-fg">
                          {humanizeEvidenceTitle(ct.about)}
                        </span>
                        <div className="flex flex-wrap items-center gap-2">
                          <span className="num text-[11.5px] text-muted tabular-nums">
                            {plural(ct.records, "record")}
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
                      {ct.query && (
                        <details className="text-[11.5px]">
                          <summary className="cursor-pointer font-medium text-muted hover:text-fg">
                            Show SQL
                          </summary>
                          <pre className="mt-1.5 max-h-44 overflow-auto whitespace-pre-wrap break-words rounded-lg border border-border/70 bg-bg px-3 py-2 font-mono text-[11px] leading-relaxed text-muted">
                            {ct.query}
                          </pre>
                        </details>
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
