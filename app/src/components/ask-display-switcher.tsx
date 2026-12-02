"use client";

import Link from "next/link";
import * as React from "react";
import { DISPLAY_FORMATS, type AskDisplayFormatId } from "@/lib/ask-commands";
import { cn } from "@/lib/cn";
import {
  ArrowDown,
  ArrowUp,
  BarChart3,
  Check,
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
} from "@/lib/icons";
import type { Answer } from "@/lib/types";
import { plural, scrubProgressUuids, typeLabel } from "@/lib/format";
import { splitTables } from "@/lib/markdown";
import { RecordCell, cellText, colLabel, formatCellValue, isHiddenColumn, isIdColumn, isMonthStartColumn } from "./answer-format";
import { SourceChip } from "./source-chip";
import { EvidenceList } from "./evidence-list";
import { AnswerStateCards } from "./answer-state-cards";
import { ChartView, type AskChart } from "./charts/chart-view";
import { chartToTable, fileName, toCsv } from "./charts/export";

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
}

const ISO_DATE_RE = /\b(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)?)\b/;
const MONTH_YEAR_RE = /\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+\d{4}\b/i;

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

function parseNumeric(raw: string | number | null | undefined): number | null {
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : null;
  if (raw === null || raw === undefined) return null;
  const cleaned = String(raw).replace(/[$,%\s,]/g, "").trim();
  if (!cleaned || !/^-?\d+(?:\.\d+)?$/.test(cleaned)) return null;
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

export function extractTable(
  answer: Answer | undefined,
  propTitle: string | undefined,
  propCols: string[] | undefined,
  propRows: (string | number | null)[][] | undefined,
): NormalizedTable | null {
  if (propCols && propCols.length > 0 && propRows) {
    const clean = stripHiddenColumns(propCols, propRows);
    return {
      title: propTitle || "Results",
      columns: clean.columns,
      rows: clean.rows,
    };
  }
  // the table the answer itself wrote is what it is about; rows it cited may be a lookup it made on the
  // way (12-01 walk: a "Kind / Status / Kind total" name lookup showed instead of the 4 Croda POs)
  const mdTable = answer?.direct_answer
    ? splitTables(answer.direct_answer).find((b) => b.kind === "table" && b.head.length > 0 && b.rows.length > 0)
    : undefined;
  if (mdTable && mdTable.kind === "table") {
    const clean = stripHiddenColumns(mdTable.head, mdTable.rows);
    return {
      title: propTitle || "Results",
      columns: clean.columns,
      rows: clean.rows,
    };
  }
  const cited = answer?.cited?.find((c) => c.columns.length > 0 && c.rows.length > 0);
  if (cited) {
    const clean = stripHiddenColumns(cited.columns, cited.rows);
    return {
      title: propTitle || cited.about || "Results",
      columns: clean.columns,
      rows: clean.rows,
      query: cited.query,
      asOf: cited.as_of,
    };
  }
  const firstChart = answer?.charts?.[0];
  if (firstChart) {
    const converted = chartToTable(firstChart);
    if (converted.columns.length > 0 && converted.rows.length > 0) {
      const clean = stripHiddenColumns(converted.columns, converted.rows);
      return {
        title: propTitle || firstChart.title,
        columns: clean.columns,
        rows: clean.rows,
        query: firstChart.sql,
        asOf: firstChart.as_of,
      };
    }
  }
  return null;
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
  const restarts = vals.every((v, i) => v === 1 ? true : v === (vals[i - 1] ?? 0) + 1);
  return up || down || (restarts && vals[0] === 1 && Math.max(...(vals as number[])) > 1);
}

/** The figure a chart of these rows shows by default: the first numeric column that is not a row ordinal. */
export function defaultMetricColumn(table: NormalizedTable, numericIndices: number[]): number {
  return numericIndices.find((c) => !isRowOrdinal(table, c)) ?? numericIndices[0];
}

export function deriveChart(
  table: NormalizedTable | null,
  kind: "bar" | "line" | "pie",
  metricColIndex?: number | null,
): AskChart | null {
  if (!table || table.columns.length < 2 || table.rows.length === 0) return null;
  const numericIndices = getChartableNumericColumns(table);
  if (numericIndices.length === 0) return null;
  const textCols = table.columns.map((_, i) => i).filter((i) => !numericIndices.includes(i));
  // name the bars by a column with one value per row (a customer), not one that repeats (a currency)
  const distinct = (i: number) => new Set(table.rows.map((r) => String(r[i] ?? "").trim())).size === table.rows.length;
  // and by a name before a code (12-01: bars read "NIUB01" where the rows also held "Three Ships")
  const codeHead = (i: number) => isIdColumn(table.columns[i]) || /\b(?:code|id|no\.?|number|#)$/i.test(colLabel(table.columns[i]).trim());
  let labelIdx = textCols.find((i) => distinct(i) && !codeHead(i)) ?? textCols.find(distinct) ?? textCols[0] ?? -1;
  if (labelIdx === -1) labelIdx = 0;

  // Plot one chosen numeric metric so incompatible Y-axis scales (e.g. Days late vs Total $) never share a Y-axis.
  const chosenIdx =
    metricColIndex != null && numericIndices.includes(metricColIndex)
      ? metricColIndex
      : defaultMetricColumn(table, numericIndices);
  const seriesIndices = [chosenIdx];
  const sliced = table.rows.slice(0, 20);
  const labels = sliced.map((r, i) => String(cellText(r[labelIdx] == null ? `Row ${i + 1}` : String(r[labelIdx])) || `Row ${i + 1}`));
  const series = seriesIndices.map((ci) => ({
    name: colLabel(table.columns[ci]),
    values: sliced.map((r) => parseNumeric(r[ci])),
  }));

  return {
    kind,
    title: table.title,
    x: table.columns[labelIdx],
    labels,
    series,
    as_of: table.asOf ?? null,
    sql: table.query ?? null,
    rows: table.rows.length,
    shown: sliced.length,
  };
}

function extractTimeline(answer: Answer | undefined, table: NormalizedTable | null): TimelineEntry[] {
  const entries: TimelineEntry[] = [];

  if (table && table.rows.length > 0) {
    const dateColIdx = table.columns.findIndex(
      (col, ci) =>
        /(date|due|eta|at|time|created|updated|promised|expected)/i.test(col) ||
        table.rows.some((r) => parseDateMs(r[ci]) !== null),
    );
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
              : `${colLabel(col)}: ${formatCellValue(row[ci], col)}`,
          )
          .filter(Boolean)
          .slice(0, 4)
          .join(" | ");
        const rawLabel = row[labelColIdx];
        const formattedTitle =
          rawLabel == null
            ? `Item ${idx + 1}`
            : labelColIdx === dateColIdx
              ? formatCellValue(rawLabel, table.columns[labelColIdx], { monthOnly })
              : formatCellValue(rawLabel, table.columns[labelColIdx]);
        entries.push({
          id: `row-${idx}`,
          dateRaw: String(rawDate),
          monthOnly,
          sortMs: ms,
          title: formattedTitle || String(rawLabel ?? `Item ${idx + 1}`),
          detail: details || colLabel(table.columns[dateColIdx]),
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
    entries.push({
      id: `fact-${fi}`,
      dateRaw,
      sortMs: ms,
      title: fact.text,
      detail: fact.sources.map((s) => s.label).filter(Boolean).join(", "),
      source: fact.sources[0]?.system,
      openUrl: fact.sources[0]?.open_url ?? null,
    });
  });

  return entries;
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

  const [tableFilter, setTableFilter] = React.useState("");
  const [sortCol, setSortCol] = React.useState<number | null>(null);
  const [sortDir, setSortDir] = React.useState<"asc" | "desc">("asc");
  const [chartKind, setChartKind] = React.useState<"bar" | "line" | "pie">("bar");
  const [chartMetricCol, setChartMetricCol] = React.useState<number | null>(null);
  const [timelineDesc, setTimelineDesc] = React.useState(false);
  const [copiedCsv, setCopiedCsv] = React.useState(false);

  const table = React.useMemo(
    () => extractTable(answer, title, columns, rows),
    [answer, columns, rows, title],
  );

  const chartMetricCols = React.useMemo(() => getChartableNumericColumns(table), [table]);
  const activeMetricCol =
    chartMetricCol != null && chartMetricCols.includes(chartMetricCol)
      ? chartMetricCol
      : table && chartMetricCols.length > 0
        ? defaultMetricColumn(table, chartMetricCols)
        : null;
  const cardColumns = React.useMemo(() => (table ? selectCardColumns(table) : []), [table]);

  const filteredAndSortedRows = React.useMemo(() => {
    if (!table) return [];
    const q = tableFilter.trim().toLowerCase();
    const filtered = q
      ? table.rows.filter((r) =>
          r.some((cell) => String(cell ?? "").toLowerCase().includes(q)),
        )
      : [...table.rows];
    if (sortCol === null) return filtered;
    const mult = sortDir === "asc" ? 1 : -1;
    return [...filtered].sort((a, b) => compareCells(a[sortCol], b[sortCol]) * mult);
  }, [sortCol, sortDir, table, tableFilter]);

  const timelineItems = React.useMemo(() => {
    const items = extractTimeline(answer, table);
    return [...items].sort((a, b) =>
      timelineDesc ? b.sortMs - a.sortMs : a.sortMs - b.sortMs,
    );
  }, [answer, table, timelineDesc]);

  const activeChart: AskChart | null = React.useMemo(() => {
    if (answer?.charts && answer.charts.length > 0) {
      const base = answer.charts[0];
      if (chartKind === base.kind || chartKind === "bar") return base;
      return { ...base, kind: chartKind };
    }
    return deriveChart(table, chartKind, activeMetricCol);
  }, [activeMetricCol, answer?.charts, chartKind, table]);

  const toggleSort = (colIndex: number) => {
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

  const canShowChart = Boolean(activeChart || chartMetricCols.length > 0 || (answer?.charts?.length ?? 0) > 0);
  const visibleFormats = React.useMemo(
    () => DISPLAY_FORMATS.filter((fmt) => fmt.id !== "chart" || canShowChart),
    [canShowChart],
  );
  const resolvedView: AskDisplayFormatId =
    activeView === "chart" && !canShowChart ? "brief" : activeView;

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

  const narrative = answer?.direct_answer?.trim() || "";
  const facts = answer?.facts ?? [];
  const subjects = answer?.subjects ?? [];
  const evidence = answer?.evidence ?? [];
  const citedTables = answer?.cited ?? [];
  const dataQueryTables = evidence.length > 0
    ? citedTables.filter((ct) => !!ct.query || ct.about !== "mail, Teams and documents")
    : citedTables;

  const counts: Partial<Record<AskDisplayFormatId, number>> = {
    table: table?.rows.length,
    cards: (answer?.state_cards?.length ?? 0) + (table?.rows.length ?? answer?.subjects?.length ?? 0),
    timeline: timelineItems.length,
    evidence: evidence.length > 0 ? evidence.length : (facts.length + citedTables.length),
  };

  return (
    <section
      data-testid="ask-display-switcher"
      aria-label="Response display options"
      className={cn(
        "rounded-lg border border-border bg-bg p-3 text-[13px] text-fg shadow-xs",
        className,
      )}
    >
      {/* Header switcher bar */}
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2 border-b border-border pb-2">
        <div
          role="tablist"
          aria-label="Display format"
          className="inline-flex flex-wrap items-center gap-0.5 rounded-md border border-border bg-surface/60 p-0.5"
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
                  "inline-flex h-7 items-center gap-1.5 rounded-[6px] px-2.5 text-[12px] transition-colors motion-reduce:transition-none cursor-pointer",
                  active
                    ? "bg-bg font-medium text-fg shadow-xs"
                    : "text-muted hover:bg-hover hover:text-fg",
                )}
              >
                <ViewIcon id={fmt.id} />
                <span>{fmt.label}</span>
                {typeof count === "number" && count > 0 && (
                  <span className="num text-[11px] text-faint">{count}</span>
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
              className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11.5px] text-muted hover:border-border-strong hover:text-fg cursor-pointer"
            >
              {copiedCsv ? <Check className="size-3 text-accent" aria-hidden /> : <Copy className="size-3" aria-hidden />}
              <span>{copiedCsv ? "Copied CSV" : "Copy CSV"}</span>
            </button>
            <button
              type="button"
              data-testid="download-csv-btn"
              onClick={handleDownloadCsv}
              className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-surface px-2 text-[11.5px] text-muted hover:border-border-strong hover:text-fg cursor-pointer"
            >
              <Download className="size-3" aria-hidden />
              <span>CSV</span>
            </button>
          </div>
        )}
      </div>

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
                  </div>
                  <span className="num text-[11.5px] text-muted">
                    {filteredAndSortedRows.length} of {plural(table.rows.length, "row")}
                  </span>
                </div>
                <div className="overflow-x-auto rounded-md border border-border">
                  <table className="w-full border-collapse text-left text-[12.5px]">
                    <thead className="border-b border-border bg-surface/70 text-[11.5px] font-medium text-muted">
                      <tr>
                        {table.columns.map((col, idx) => {
                          const sorted = sortCol === idx;
                          return (
                            <th
                              key={col}
                              scope="col"
                              className={cn(
                                "px-2.5 py-2 whitespace-nowrap",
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
                                <span>{colLabel(col)}</span>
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
                    <tbody className="divide-y divide-border">
                      {filteredAndSortedRows.length === 0 ? (
                        <tr>
                          <td
                            colSpan={table.columns.length}
                            className="px-3 py-4 text-center text-[12px] text-muted"
                          >
                            No rows match the current filter.
                          </td>
                        </tr>
                      ) : (
                        filteredAndSortedRows.map((row, ri) => (
                          <tr key={ri} className="hover:bg-hover/60">
                            {table.columns.map((col, ci) => {
                              const raw = row[ci];
                              const display =
                                raw === null || raw === undefined
                                  ? ""
                                  : isIdColumn(col)
                                    ? cellText(String(raw))
                                    : formatCellValue(raw, col, { monthOnly: monthStartCols[ci] });
                              return (
                                <td
                                  key={col}
                                  className={cn(
                                    "px-2.5 py-1.5 whitespace-nowrap num",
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
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <span className="text-[12.5px] font-medium text-fg">{activeChart.title}</span>
                  <div className="flex flex-wrap items-center gap-2">
                    {(!answer?.charts || answer.charts.length === 0) && table && chartMetricCols.length > 1 && (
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
                                selected ? "bg-bg font-medium text-fg" : "text-muted hover:text-fg",
                              )}
                            >
                              {colLabel(table.columns[ci])}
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
                          aria-pressed={chartKind === opt.id}
                          data-testid={`chart-kind-${opt.id}`}
                          onClick={() => setChartKind(opt.id)}
                          className={cn(
                            "inline-flex h-6 items-center gap-1 rounded-sm px-2 text-[11.5px] cursor-pointer",
                            chartKind === opt.id
                              ? "bg-bg font-medium text-fg"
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
              </>
            )}
          </div>
        )}

        {resolvedView === "cards" && (
          <div className="space-y-3">
            <AnswerStateCards cards={answer?.state_cards} />
            {table && table.rows.length > 0 ? (
              <div className="grid grid-cols-1 gap-2.5 sm:grid-cols-2">
                {filteredAndSortedRows.slice(0, 24).map((row, idx) => (
                  <article
                    key={idx}
                    data-testid={`display-card-${idx}`}
                    className="rounded-md border border-border bg-surface/50 p-2.5"
                  >
                    <div className="mb-1.5 flex items-center justify-between gap-2">
                      <div className="truncate font-medium text-fg">
                        {isIdColumn(table.columns[0]) && row[0] != null ? (
                          <RecordCell value={String(row[0])} kind={colLabel(table.columns[0])} />
                        ) : (
                          formatCellValue(row[0] ?? `Record ${idx + 1}`, table.columns[0], { monthOnly: monthStartCols[0] })
                        )}
                      </div>
                      <span className="text-[11px] text-faint">#{idx + 1}</span>
                    </div>
                    <dl className="grid grid-cols-2 gap-x-3 gap-y-1 text-[11.5px]">
                      {cardColumns.map((colIdx) => {
                        const col = table.columns[colIdx];
                        const val = row[colIdx];
                        return (
                          <div key={col} className="min-w-0">
                            <dt className="truncate text-faint">{colLabel(col)}</dt>
                            <dd className="truncate font-medium text-fg num">
                              {val == null || val === ""
                                ? "-"
                                : formatCellValue(val, col, { monthOnly: monthStartCols[colIdx] })}
                            </dd>
                          </div>
                        );
                      })}
                    </dl>
                  </article>
                ))}
              </div>
            ) : subjects.length > 0 ? (
              <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                {subjects.map((sub) => (
                  <Link
                    key={sub.object_id}
                    href={sub.open_url}
                    className="flex items-center justify-between gap-2 rounded-md border border-border bg-surface/50 px-3 py-2 hover:border-border-strong hover:bg-hover"
                  >
                    <div className="min-w-0">
                      <div className="truncate text-[12.5px] font-medium text-fg">{sub.label}</div>
                      <div className="text-[11px] text-muted">{typeLabel(sub.type) || sub.type}</div>
                    </div>
                    <ExternalLink className="size-3.5 shrink-0 text-muted" aria-hidden />
                  </Link>
                ))}
              </div>
            ) : (answer?.state_cards?.length ?? 0) > 0 ? null : (
              <p className="text-[12.5px] text-muted">No card items extracted from this answer.</p>
            )}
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
                  {timelineItems.map((item) => (
                    <li key={item.id} className="relative rounded-lg border border-border/70 bg-surface/40 px-3 py-2 space-y-0.5">
                      <span
                        className="absolute -left-[22px] top-2.5 size-2.5 rounded-full border-2 border-accent bg-bg"
                        aria-hidden
                      />
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <span className="font-mono text-[11px] font-medium text-accent">
                          {formatCellValue(item.dateRaw, "date", { monthOnly: item.monthOnly })}
                        </span>
                        {item.source && (
                          <span className="rounded-sm border border-border bg-bg px-1.5 py-0.5 text-[10.5px] text-muted">
                            {item.source}
                          </span>
                        )}
                      </div>
                      <div className="text-[12.5px] font-medium text-fg">{item.title}</div>
                      {item.detail && <div className="text-[11.5px] text-muted">{item.detail}</div>}
                    </li>
                  ))}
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
                  {subjects.map((sub) => (
                    <Link
                      key={sub.object_id}
                      href={sub.open_url}
                      className="inline-flex items-center gap-1.5 rounded-md border border-border bg-surface/60 px-2.5 py-1 text-[12px] font-medium text-fg hover:border-border-strong hover:bg-hover"
                    >
                      <span>{sub.label}</span>
                      <span className="text-[11px] font-normal text-muted">{typeLabel(sub.type) || sub.type}</span>
                      <ExternalLink className="size-3 shrink-0 text-muted" aria-hidden />
                    </Link>
                  ))}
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
                {dataQueryTables.map((ct, idx) => (
                  <div
                    key={idx}
                    className="space-y-2 rounded-xl border border-border/80 bg-surface/35 p-3"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <span className="text-[13px] font-medium text-fg">
                        {humanizeEvidenceTitle(ct.about)}
                      </span>
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="num text-[11.5px] text-muted">
                          {plural(ct.records, "record")}
                          {ct.as_of ? ` · as of ${cellText(ct.as_of)}` : ""}
                        </span>
                        {(ct.rows?.length ?? 0) > 0 && table && (
                          <button
                            type="button"
                            onClick={() => setView("table")}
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
                ))}
              </div>
            )}
            {evidence.length === 0 && dataQueryTables.length === 0 && facts.length === 0 && subjects.length === 0 && (
              <p className="text-[12.5px] text-muted">No attached source queries or citations.</p>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
