"use client";

import { BarChart3, Bookmark, Brain, Check, ChevronRight, Code2, Copy, CornerDownRight, Download, Ellipsis, FileText, FolderUp, Mail, PanelRightOpen, Pin, ShieldAlert, ShieldCheck, StickyNote, Table2, Workflow } from "@/lib/icons";
import { pinToHome } from "@/lib/home-pins";
import { tableToMarkdown } from "@/lib/ask-port";
import { CopyMarkdownButton, PortToChartsButton, PortToSwitchButton, ReadAloudButton } from "./ask-answer-actions";
import { AskDisplaySwitcher } from "./ask-display-switcher";
import { EvidenceList } from "./evidence-list";
import type { AskDisplayFormatId } from "@/lib/ask-commands";
import { chartFromRows, colLabel, formatCellValue, groupWorking, isHiddenColumn, isIdColumn, isMonthStartColumn, isRecordNumber, Proof, RecordCell } from "@/components/answer-format";
import Link from "next/link";
import { Fragment, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { formatDate, plural } from "@/lib/format";
import { useReveal } from "@/lib/reveal";
import { parseMarkdown } from "@/lib/markdown";
import { savedUser, toggleSaved, useSaved } from "@/lib/saved";
import type { ActionResult, Answer, CardActionOffer, EmailDraftPrepared, StatementRead } from "@/lib/types";
import { ASSIST_JOB_CONFIRM, getSharePointFolders, prepareEmailDraft, readStatement, requestAssistJob, saveInsight, saveInsightAnswer, saveMemory, type InsightAnswerSaveItem, type SharePointFolderInfo } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { saveCsv } from "@/components/charts/export";
import { ShowWork } from "./query-work";
import { ActionDialog } from "./card-actions";
import { ExcelExportButton } from "./excel-export-button";
import { DefinitionLines } from "./definition-lines";
import { AnswerCharts, pinChartSpec, type AskChart, withoutChartBlocks } from "./answer-chart";
import { AskDrafts, AttachmentNotes } from "./ask-drafts";
import { AskSchedulePopover } from "./ask-schedule-popover";
import { WorkItems } from "./work-items";
import { Feedback } from "./feedback";
import { PreparedChanges } from "./prepared-change";
import { ProposalCards } from "./proposal-cards";
import { SharePointUploadPopover } from "./artifacts/sharepoint-upload-popover";
import type { ArtifactBadgeType, GalleryArtifact } from "./artifacts/artifacts-studio";
import { ErrorNotice } from "./ui/notice";
import { useViewingAs } from "./view-as";
import { useAuth } from "@/components/auth";
import { isOpsReader } from "@/components/shell-access";
import { cn } from "@/lib/cn";
import { inlines, splitTables, type Segment } from "@/lib/markdown";
export { splitTables, type Segment };
import { Inlines, RichText, checked, normalizeCurrencyTrailingZeros } from "./rich-text";

export type Cited = NonNullable<Answer["cited"]>[number];

export interface CanvasArtifact {
  id: string;
  kind: "chart" | "table" | "document";
  title: string;
  subtitle: string;
  question: string;
  charts?: AskChart[];
  table?: {
    head: string[];
    rows: (string | null)[][];
    sql?: string | null;
    asOf?: string | null;
    totalRows?: number | null;
    truncated?: boolean;
  };
  documents?: NonNullable<Answer["documents"]>;
  cited?: Cited[];
  summary?: string;
}

const ARTIFACT_LEAD_FILLER = /^(?:please\s+|can\s+you\s+|could\s+you\s+|show\s+me\s+|tell\s+me\s+(?:about\s+)?|give\s+me\s+|list\s+(?:all\s+)?|find\s+(?:all\s+)?|check\s+(?:on\s+)?)/i;

function cleanArtifactTitle(raw: string | null | undefined, fallback: string, fromQuestion = false): string {
  const text = (raw || "").trim();
  if (!text) return fallback;
  let cleaned = text.replace(/^Focus\s+on\s+[^:]+:\s*/i, "").replace(/\s+/g, " ").trim();
  if (fromQuestion) {
    const firstBreak = cleaned.search(/[?!.]\s+/);
    if (firstBreak >= 10) cleaned = cleaned.slice(0, firstBreak).trim();
    cleaned = cleaned.replace(ARTIFACT_LEAD_FILLER, "").replace(/[?!.]+$/, "").trim();
    // Collapse verbose multi-clause prompts (e.g. "Soapbox shipments and vendor discussions with ...") into the leading topic.
    if (cleaned.length > 44) {
      const clause = cleaned.split(/\s+(?:and|with|about|where|that|which)\s+/i)[0]?.trim();
      if (clause && clause.length >= 10) cleaned = clause;
    }
  }
  if (!cleaned) return fallback;
  const maxLen = fromQuestion ? 44 : 56;
  if (cleaned.length > maxLen) {
    const cut = cleaned.slice(0, maxLen);
    const space = cut.lastIndexOf(" ");
    cleaned = (space >= 12 ? cut.slice(0, space) : cut).replace(/[,;:\-?!.]+$/, "").trim();
  }
  if (!cleaned) return fallback;
  return cleaned[0].toUpperCase() + cleaned.slice(1);
}

function filterHiddenTableColumns(
  head: string[],
  rows: (string | null)[][],
): { head: string[]; rows: (string | null)[][] } {
  const keep = head
    .map((h, i) => (isHiddenColumn(h, rows, i) ? -1 : i))
    .filter((i) => i >= 0);
  if (keep.length === 0 || keep.length === head.length) return { head, rows };
  return {
    head: keep.map((i) => head[i]),
    rows: rows.map((r) => keep.map((i) => r[i] ?? null)),
  };
}

/** Pure: extract side-panel deliverable artifacts (charts, structured tables, generated documents) from an answer. */
export function artifactsFromAnswer(
  answer: Answer | undefined,
  charts: AskChart[] | undefined,
  question: string | undefined,
  turnId = "turn",
): CanvasArtifact[] {
  const out: CanvasArtifact[] = [];
  const activeCharts = (answer?.charts && answer.charts.length > 0 ? answer.charts : charts) ?? [];
  const cited = answer?.cited ?? [];
  const q = (answer?.question || question || "Workbench result").trim();
  const shortQ = cleanArtifactTitle(q, "Workbench result", true);
  const summary = answer?.direct_answer ?? "";

  if (activeCharts.length > 0) {
    const first = activeCharts[0];
    const pointCount = first.labels?.length ?? first.rows ?? 0;
    const subtitleParts = [
      activeCharts.length > 1 ? `${activeCharts.length} charts` : "Interactive chart",
      pointCount > 0 ? plural(pointCount, "point") : null,
      first.as_of ? `as of ${formatDate(first.as_of)}` : null,
    ].filter(Boolean);
    out.push({
      id: `${turnId}:chart`,
      kind: "chart",
      title: cleanArtifactTitle(first.title, shortQ),
      subtitle: subtitleParts.join(" · "),
      question: q,
      charts: activeCharts,
      cited,
      summary,
    });
  } else {
    const dataSource = cited.find((t) => (t.columns ?? []).length > 0 && (t.rows ?? []).length > 0);
    const mdTable = !dataSource && summary ? splitTables(summary).find((s) => s.kind === "table") : undefined;
    if (dataSource) {
      const cleanDs = filterHiddenTableColumns(dataSource.columns ?? [], dataSource.rows ?? []);
      out.push({
        id: `${turnId}:table`,
        kind: "table",
        title: cleanArtifactTitle(dataSource.about, shortQ),
        subtitle: `Data table · ${plural(dataSource.records || cleanDs.rows.length, "row")}`,
        question: q,
        table: {
          head: cleanDs.head,
          rows: cleanDs.rows,
          sql: dataSource.query ?? null,
          asOf: dataSource.as_of ?? null,
          totalRows: dataSource.records,
          truncated: cleanDs.rows.length < dataSource.records,
        },
        cited,
        summary,
      });
    } else if (mdTable && mdTable.kind === "table" && mdTable.rows.length > 0) {
      const cleanMd = filterHiddenTableColumns(mdTable.head, mdTable.rows);
      out.push({
        id: `${turnId}:table`,
        kind: "table",
        title: shortQ,
        subtitle: `Data table · ${plural(cleanMd.rows.length, "row")}`,
        question: q,
        table: {
          head: cleanMd.head,
          rows: cleanMd.rows,
        },
        cited,
        summary,
      });
    }
  }

  const docs = answer?.documents ?? [];
  if (docs.length > 0) {
    const first = docs[0];
    const kb = Math.max(1, Math.round(first.size / 1024));
    out.push({
      id: `${turnId}:document`,
      kind: "document",
      title: docs.length === 1 ? first.name : `${first.name} (${docs.length} files)`,
      subtitle: docs.length === 1 ? `Generated file · ${kb} KB` : `${docs.length} generated files`,
      question: q,
      documents: docs,
      cited,
      summary,
    });
  }

  return out;
}

/** Pure: how many records the Sources line opens to. */
export function sourceCount(cited: Cited[] | null | undefined): number {
  return (cited ?? []).reduce((n, t) => n + t.records, 0);
}

/** ``written``: a table the answer wrote (its cells' **bold** is bold, never shown as asterisks); else rows as read from the records, shown as they are. */
// a code, number, currency amount, date, or short status stays on one line: the table scrolls
// instead of breaking "16,704.00 CAD" or "Nothing yet" onto two lines
const NOWRAP_CELL = /^(?:[-−+(]?(?:[A-Z]{1,3})?[$€£]?\d[\d,]*(?:\.\d+)?%?\)?(?:\s+\(unverified\))?(?:\s+[A-Za-z]{1,4})?|\d{1,2}\s+[A-Za-z]{3}\s+\d{4}|\S{1,24}|[A-Za-z0-9][A-Za-z0-9 .,'/-]{0,17})$/;

// a column whose every filled cell is a number (an amount, a count, a percentage, a duration
// with a unit, allowing placeholder dashes like "-" or "–") lines up on the right, in the page's
// own font with tabular digits
const NUMBER_CELL = /^[-−+(]?(?:[A-Z]{1,3})?[$€£]?\d[\d,]*(?:\.\d+)?%?\)?(?:\s+\(unverified\))?(?:\s?[A-Za-z]{1,4}\b)?(?:\s+\(unverified\))?$/;
const MISSING_CELL = /^(?:[-–]|n\/a)$/i;
const numericColumn = (rows: (string | null)[][], j: number) => {
  const cells = rows.map((r) => (r[j] ?? "").replace(/\*\*/g, "").trim()).filter((c) => c !== "");
  const nonMissing = cells.filter((c) => !MISSING_CELL.test(c));
  return nonMissing.length > 0 && nonMissing.every((c) => NUMBER_CELL.test(c));
};

function Table({ head: rawHead, rows: rawRows, caption, written = false, exportTitle, sql, asOf, totalRows, truncated }: {
  head: string[]; rows: (string | null)[][]; caption?: ReactNode; written?: boolean;
  exportTitle?: string; sql?: string | null; asOf?: string | null;
  totalRows?: number | null; truncated?: boolean;
}) {
  const filtered = useMemo(
    () => (written ? { head: rawHead, rows: rawRows } : filterHiddenTableColumns(rawHead, rawRows)),
    [rawHead, rawRows, written],
  );
  const head = filtered.head;
  const rows = filtered.rows;
  const labels = head.map((h) => (written ? h : colLabel(h)));
  const ids = labels.map((h) => isIdColumn(h));
  const monthCols = useMemo(
    () => (written ? head.map(() => false) : head.map((h, j) => isMonthStartColumn(h, rows, j))),
    [head, rows, written],
  );
  const cell = (text: string, j: number) =>
    ids[j] && isRecordNumber(text)
      ? <RecordCell value={text.replace(/\*\*/g, "").trim()} kind={labels[j]} />
      : written
        ? text.includes("\n")
          ? text.split("\n").map((part, k) => <Fragment key={k}>{k > 0 && <br />}<Inlines xs={inlines(part)} /></Fragment>)
          : <Inlines xs={inlines(text)} />
        : checked(formatCellValue(text, head[j], { monthOnly: monthCols[j] }));
  // a long table shows its first rows and "Show all N rows" opens the rest
  const [all, setAll] = useState(false);
  const [copiedTable, setCopiedTable] = useState(false);
  // record numbers read left like names; amounts and counts line up on the right
  const right = head.map((_, j) => !ids[j] && numericColumn(rows, j));
  const shown = all ? rows : rows.slice(0, FIRST_ROWS); // guard-ok: the first rows; the control below shows all
  const tabTitle = exportTitle || (typeof caption === "string" ? caption : "Table");
  const copyTable = async () => {
    const md = tableToMarkdown(labels, rows, typeof caption === "string" ? caption : null);
    if (!md) return;
    try {
      await navigator.clipboard?.writeText(md);
      setCopiedTable(true);
      window.setTimeout(() => setCopiedTable(false), 1800);
    } catch {
      // ignore clipboard errors
    }
  };
  return (
    <div className="ask-table-card min-w-0 max-w-full overflow-hidden rounded-xl border border-border/60 bg-surface/25 px-3 py-1.5">
      <div className="table-scroll max-w-full overflow-x-auto pb-0.5">
        <table className="answer-table w-full border-collapse text-[14px] [overflow-wrap:normal]">
          {caption && <caption className="pb-2 text-left text-[13px] text-muted">{caption}</caption>}
          <thead>
            <tr className="border-b border-border-strong">
              {head.map((h, i) => (
                <th key={i} className={`px-2.5 py-2 first:pl-0 last:pr-2 text-[13px] font-medium text-muted whitespace-nowrap ${right[i] ? "text-right" : "text-left"}`}>
                  {written ? <Inlines xs={inlines(h)} /> : labels[i]}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((r, i) => (
              <tr key={i} className="border-b border-border/70 last:border-0 hover:bg-hover/40">
                {head.map((_, j) => {
                  const raw = (r[j] ?? "").replace(/\*\*/g, "").trim();
                  const nowrap = right[j] || NOWRAP_CELL.test(raw);
                  return (
                    <td key={j} className={`px-2.5 py-2.5 first:pl-0 last:pr-2 align-top tabular-nums${right[j] ? " text-right" : ""}${nowrap ? " whitespace-nowrap" : " min-w-0"}`}>
                      {cell(r[j] ?? "", j)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {rows.length > 0 && (
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1 border-t border-border/70 py-1.5">
          {rows.length > FIRST_ROWS && (
            <button type="button" className="mr-1 cursor-pointer text-[12px] font-medium text-fg underline decoration-border-strong underline-offset-4 hover:decoration-fg" aria-expanded={all} onClick={() => setAll((a) => !a)}>
              {all ? "Show fewer rows" : `Show all ${rows.length.toLocaleString("en-US")} rows`}
            </button>
          )}
          <button
            type="button"
            onClick={() => void copyTable()}
            className={UTIL_BTN}
            data-testid="table-copy-md-btn"
            title="Copy table as Markdown"
          >
            {copiedTable ? (
              <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
            ) : (
              <Copy className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            )}
            <span>{copiedTable ? "Copied" : "Copy"}</span>
          </button>
          {!written && (
            <>
              <button
                type="button"
                onClick={() => saveCsv(head, rows, tabTitle)}
                className="inline-flex h-7 items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg active:scale-[0.98] cursor-pointer"
                data-testid="csv-export-btn"
              >
                <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                CSV
              </button>
              <ExcelExportButton
                title={tabTitle}
                className={UTIL_BTN}
                req={() => ({
                  title: tabTitle,
                  tables: [{
                    title: tabTitle,
                    columns: head,
                    rows,
                    sql: sql ?? null,
                    as_of: asOf ?? null,
                    total_rows: totalRows ?? null,
                    truncated: Boolean(truncated || (totalRows != null && rows.length < totalRows)),
                  }],
                })}
              />
            </>
          )}
        </div>
      )}
    </div>
  );
}

const FIRST_ROWS = 100;

/** Structured result profile strip for one cited source (GG2): rows read, time range, views/sources, and coverage note. */
function SourceProfile({ t }: { t: Cited }) {
  const p = t.profile;
  if (!p) return null;
  const views = (p.views ?? []).length > 0 ? (p.views ?? []) : (t.work?.views ?? []);
  const rowsText = p.exact === false
    ? `At least ${p.rows_read.toLocaleString("en-US")} ${p.rows_read === 1 ? "row" : "rows"} read`
    : p.rows_shown < p.rows_read
      ? `${p.rows_read.toLocaleString("en-US")} rows read (showing ${p.rows_shown.toLocaleString("en-US")})`
      : `${p.rows_read.toLocaleString("en-US")} ${p.rows_read === 1 ? "row" : "rows"} read`;
  return (
    <div className="rounded-lg border border-border/70 bg-surface/50 px-3 py-2 text-[12px] text-muted" data-testid="source-profile">
      <dl className="flex flex-wrap gap-x-4 gap-y-1">
        <div className="flex items-baseline gap-1.5">
          <dt className="text-faint">Rows read</dt>
          <dd className="font-medium text-fg tabular-nums">{rowsText}</dd>
        </div>
        {p.time_range && (
          <div className="flex items-baseline gap-1.5">
            <dt className="text-faint">Time range</dt>
            <dd className="text-fg tabular-nums">{p.time_range}</dd>
          </div>
        )}
        {views.length > 0 && (
          <div className="flex items-baseline gap-1.5">
            <dt className="text-faint">Sources consulted</dt>
            <dd className="text-fg">{views.map((v) => colLabel(v)).join(", ")}</dd>
          </div>
        )}
      </dl>
      {p.coverage_note && (
        <p className="mt-1 text-risk" data-testid="source-coverage-note">{p.coverage_note}</p>
      )}
    </div>
  );
}

/** Coverage rows and missing/uncaptured coverage summary shown inside the expandable Sources panel (GG2). */
function SourcesCoverage({ coverage, notFound }: { coverage: NonNullable<Answer["coverage"]>; notFound: NonNullable<Answer["not_found"]> }) {
  if (coverage.length === 0 && notFound.length === 0) return null;
  return (
    <div className="space-y-1.5 rounded-lg border border-border/70 bg-surface/50 px-3 py-2 text-[12px]" data-testid="sources-coverage">
      <p className="proof-label">Coverage</p>
      {coverage.length > 0 && (
        <ul className="space-y-1 text-fg">
          {coverage.map((p, i) => (
            <li key={i} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 border-t border-border/60 pt-1 first:border-0 first:pt-0">
              <span className="min-w-0">
                {p.part}
                {p.period ? <span className="text-muted"> ({p.period})</span> : null}
              </span>
              <span className="shrink-0 text-muted tabular-nums">{partLine(p)}</span>
            </li>
          ))}
        </ul>
      )}
      {notFound.length > 0 && (
        <ul className="space-y-0.5 border-t border-border/60 pt-1.5 text-muted first:border-0 first:pt-0" data-testid="sources-coverage-gaps">
          {notFound.map((g, i) => (
            <li key={i}>
              Not captured: {g.what} (expected in {g.where_it_would_live}).
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/** One source of an answer: its rows, what its query reads and filters on (each filter can be changed, read again as the reader), and the query itself. */
function CitedSource({ t }: { t: Cited }) {
  const [again, setAgain] = useState<StatementRead | null>(null);
  const tRows = t.rows ?? [];
  const tCols = t.columns ?? [];
  const caption = again
    ? `Read again with your filters: ${plural(again.row_count, "row")}${again.truncated ? " (more not shown)" : ""}${again.as_of ? `, as of ${formatDate(again.as_of)}` : ""}`
    : `${t.about}${t.as_of ? `, as of ${formatDate(t.as_of)}` : ""}${tRows.length < t.records ? ` (first ${tRows.length} of ${t.records})` : ""}`;
  const rows = again ? again.rows : tRows;
  const totalRows = again ? (again.total_rows ?? (again.truncated ? null : again.row_count)) : t.records;
  const truncated = again ? (again.truncated || (again.total_rows != null && again.rows.length < again.total_rows)) : tRows.length < t.records;
  return (
    <div className="space-y-1.5">
      <SourceProfile t={t} />
      <Table
        head={again ? again.columns : tCols}
        rows={rows}
        caption={caption}
        exportTitle={t.about}
        sql={again ? again.sql : t.query}
        asOf={again ? again.as_of : t.as_of}
        totalRows={totalRows}
        truncated={truncated}
      />
      {t.query && t.work && (
        <ShowWork
          work={t.work}
          testId="simple-work"
          read={async (edits) => setAgain(await readStatement(t.query ?? "", edits))}
          onReset={() => setAgain(null)}
        />
      )}
      {t.query && (
        <details className="text-[12px]" data-testid="simple-query">
          <summary className="cursor-pointer text-muted">Query</summary>
          <pre className="mt-1 overflow-x-auto whitespace-pre-wrap rounded border border-border p-2 font-mono">{again ? again.sql : t.query}</pre>
        </details>
      )}
    </div>
  );
}

/** The answer as written: prose in the body face, its tables as tables. */
/** One part of the question as read (Ask plan A3b-4): read with what it found, or not read. */
export function partLine(p: { reads?: number; found?: number }): string {
  if (!p.reads) return "not read";
  return p.found ? `read, ${p.found.toLocaleString()} found` : "read, nothing found";
}

/** The second check of the answer against the records (Ask plan A4), in one line: what it found and how long it took;
 * a claim it still disagrees with is written under the answer itself. */
/** The answer's figures read again with no model call (server ``ask_inspect``): the one
 * "Checked: ..." line for everyone; each check with its figures for an Advanced reader. */
export function InspectLine({ inspect }: { inspect: NonNullable<Answer["inspect"]> }) {
  const { state } = useAuth();
  const advanced = state.status === "signed-in" && isOpsReader(state.me);
  const bad = inspect.status === "disagrees";
  return (
    <div className="space-y-1 text-[12.5px] leading-5" data-testid="simple-inspect">
      <p className={cn("flex items-start gap-1.5", bad ? "text-risk" : "text-muted")}>
        {bad ? <ShieldAlert className="mt-0.5 size-3.5 shrink-0" strokeWidth={2} aria-hidden /> : <ShieldCheck className="mt-0.5 size-3.5 shrink-0 text-ok" strokeWidth={2} aria-hidden />}
        <span>{inspect.plain}</span>
      </p>
      {advanced && (inspect.detail ?? []).length > 0 && (
        <ul className="space-y-0.5 pl-5 text-[12px] text-muted tabular-nums" data-testid="simple-inspect-detail">
          {(inspect.detail ?? []).map((d, i) => <li key={i}>{d}</li>)}
        </ul>
      )}
    </div>
  );
}

export function checkLine(c: NonNullable<Answer["check"]>): string {
  const n = plural(c.claims ?? 0, "statement");
  switch (c.status) {
    case "checked": return `Checked against what was read: nothing found wrong (${Math.round(c.seconds ?? 0)} s).`;
    case "repaired": return `Checked against what was read: ${n} sent back for correction.`;
    case "flagged": return `Checked against what was read: the check found a conflict or could not confirm ${n}; shown as written.`;
    case "disagrees": return `Checked against what was read: ${n}; it still disagrees with what is noted under the answer.`;
    default: return `Not checked against what was read: ${c.why ?? "the check did not run"}.`;
  }
}

const CHART_TOKEN = /\[\[chart:(\d+)\]\]/g;

function renderProseWithInlineCharts(
  text: string,
  charts: AskChart[],
  placed: Set<number>,
  chartQuestion: string | undefined,
  keyPrefix: string,
): ReactNode[] {
  const parts: ReactNode[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  CHART_TOKEN.lastIndex = 0;
  while ((match = CHART_TOKEN.exec(text)) !== null) {
    const before = text.slice(last, match.index).trim();
    if (before) {
      parts.push(<RichText key={`${keyPrefix}-t-${last}`} blocks={parseMarkdown(before)} rawText={before} linkRecords className="space-y-2 text-[15px] leading-relaxed" />);
    }
    const idx = Number(match[1]);
    if (Number.isInteger(idx) && idx >= 0 && idx < charts.length && !placed.has(idx)) {
      placed.add(idx);
      parts.push(<AnswerCharts key={`${keyPrefix}-c-${idx}`} charts={[charts[idx]]} question={chartQuestion} />);
    }
    last = match.index + match[0].length;
  }
  const after = text.slice(last).trim();
  if (after) {
    parts.push(<RichText key={`${keyPrefix}-t-${last}`} blocks={parseMarkdown(after)} rawText={after} linkRecords className="space-y-2 text-[15px] leading-relaxed" />);
  }
  return parts;
}

/** Pure: a written table that only repeats a chart's own rows (one row per point, one column per
 *  series beside the label). The chart's card shows those rows under Table, so it is not shown twice. */
export function sameAsChart(head: string[], rows: string[][], charts: AskChart[]): boolean {
  return charts.some((c) => !c.panels?.length && c.kind !== "table" && c.labels.length >= 2 && rows.length === c.labels.length
    && head.length === c.series.length + 1
    && rows.every((r, i) => sameLabel(r[0], c.labels[i])));
}
const norm = (v: unknown) => String(v ?? "").trim().toLowerCase().replace(/[*_`]/g, "");
const MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"];
/** The month a label names (1 to 12), from "Mar", "March 2026", "2026-03" or a bare "3". */
function monthOf(v: string): number | null {
  const w = MONTHS.findIndex((m) => v.startsWith(m));
  if (w >= 0) return w + 1;
  const iso = /^\d{4}-(\d{2})/.exec(v);
  if (iso) return Number(iso[1]);
  return /^\d{1,2}$/.test(v) && Number(v) >= 1 && Number(v) <= 12 ? Number(v) : null;
}
function sameLabel(a: unknown, b: unknown): boolean {
  const x = norm(a), y = norm(b);
  if (!x || !y) return false;
  if (x === y || x.startsWith(y) || y.startsWith(x)) return true;
  const mx = monthOf(x), my = monthOf(y);
  return mx != null && mx === my;
}

export function AnswerText({
  text,
  muted = false,
  charts,
  chartQuestion,
}: {
  text: string;
  muted?: boolean;
  charts?: AskChart[];
  chartQuestion?: string;
}) {
  const allCharts = charts ?? [];
  const segments = splitTables(text);

  if (allCharts.length === 0) {
    return (
      <div className={muted ? "min-w-0 max-w-full space-y-3 text-muted" : "min-w-0 max-w-full space-y-3"} data-testid="simple-answer-text">
        {segments.map((s, i) =>
          s.kind === "table" ? <Table key={i} head={s.head} rows={s.rows} written /> : <RichText key={i} blocks={parseMarkdown(s.text)} rawText={s.text} linkRecords className="space-y-2 text-[15px] leading-relaxed" />,
        )}
      </div>
    );
  }

  // First honor any explicit [[chart:N]] inline markers in the prose.
  const placed = new Set<number>();
  const hasMarkers = segments.some((s) => s.kind === "text" && /\[\[chart:\d+\]\]/.test(s.text));
  if (hasMarkers) {
    for (const s of segments) {
      if (s.kind !== "text") continue;
      for (const m of s.text.matchAll(CHART_TOKEN)) {
        const idx = Number(m[1]);
        if (Number.isInteger(idx) && idx >= 0 && idx < allCharts.length) placed.add(idx);
      }
    }
  }
  const remaining = allCharts.filter((_, idx) => !placed.has(idx));
  const chartBlock = remaining.length > 0 ? <AnswerCharts key="answer-charts-top" charts={remaining} question={chartQuestion} /> : null;
  const renderedInline = new Set<number>();

  // Place unpositioned charts right after the opening summary paragraph (before any
  // Markdown table or bullet list), or at the top if the answer starts with a table/list.
  const nodes: ReactNode[] = [];
  let inserted = !chartBlock;

  segments.forEach((s, i) => {
    if (s.kind === "table") {
      if (!inserted && chartBlock) {
        nodes.push(chartBlock);
        inserted = true;
      }
      // the same rows the chart draws are already a click away in its card's Table view
      if (!sameAsChart(s.head, s.rows, allCharts)) nodes.push(<Table key={`seg-${i}`} head={s.head} rows={s.rows} written />);
      return;
    }

    if (hasMarkers && /\[\[chart:\d+\]\]/.test(s.text)) {
      if (!inserted && chartBlock && i === 0) {
        const firstMarker = s.text.search(/\[\[chart:\d+\]\]/);
        const beforeFirst = s.text.slice(0, firstMarker).trim();
        const beforeBlocks = beforeFirst ? parseMarkdown(beforeFirst) : [];
        if (beforeBlocks.length === 0 || beforeBlocks[0].kind !== "p") {
          nodes.push(chartBlock);
          inserted = true;
        }
      }
      nodes.push(...renderProseWithInlineCharts(s.text, allCharts, renderedInline, chartQuestion, `seg-${i}`));
      if (!inserted && chartBlock) {
        nodes.push(chartBlock);
        inserted = true;
      }
      return;
    }

    const blocks = parseMarkdown(s.text);
    if (!inserted && chartBlock) {
      if (blocks.length > 0 && blocks[0].kind === "p") {
        nodes.push(<RichText key={`seg-${i}-lead`} blocks={[blocks[0]]} linkRecords className="space-y-2 text-[15px] leading-relaxed" />);
        nodes.push(chartBlock);
        inserted = true;
        if (blocks.length > 1) {
          const restRaw = s.text.split(/\n\s*\n/).slice(1).join("\n\n");
          nodes.push(<RichText key={`seg-${i}-rest`} blocks={blocks.slice(1)} rawText={restRaw || undefined} linkRecords className="space-y-2 text-[15px] leading-relaxed" />);
        }
        return;
      }
      nodes.push(chartBlock);
      inserted = true;
    }
    nodes.push(<RichText key={`seg-${i}`} blocks={blocks} rawText={s.text} linkRecords className="space-y-2 text-[15px] leading-relaxed" />);
  });

  if (!inserted && chartBlock) {
    nodes.push(chartBlock);
  }

  return (
    <div className={muted ? "min-w-0 max-w-full space-y-3 text-muted" : "min-w-0 max-w-full space-y-3"} data-testid="simple-answer-text">
      {nodes}
    </div>
  );
}

/** Plain-language reasoning steps ("How this was calculated") distilled from the answer's verified measures, queried views/filters, and formula working. */
export function calculationSteps(answer: Answer): string[] {
  const steps: string[] = [];
  const seen = new Set<string>();
  const add = (line: string) => {
    const clean = line.trim();
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      steps.push(clean);
    }
  };
  for (const d of answer.definitions ?? []) {
    add(`Used verified measure ${d.name} (${d.owner}): ${d.definition}`);
  }
  for (const t of answer.cited ?? []) {
    if (!t.query) continue;
    const views = (t.work?.views ?? []).length > 0 ? t.work!.views : (t.profile?.views ?? []);
    const viewLabel = views.length > 0 ? views.map((v) => v.replace(/_/g, " ")).join(", ") : t.about;
    const filters = (t.work?.filters ?? []).map((f) => f.text).filter(Boolean);
    const filterPart = filters.length > 0 ? ` filtered by ${filters.slice(0, 3).join(" and ")}${filters.length > 3 ? ` (+${filters.length - 3} more)` : ""}` : "";
    const countPart = t.records > 0 ? ` (${plural(t.records, "row")})` : "";
    add(`Read ${viewLabel}${filterPart}${countPart}.`);
  }
  for (const w of answer.working ?? []) {
    add(w);
  }
  return steps;
}

const UTIL_BTN =
  "inline-flex h-7 items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg active:scale-[0.98] disabled:opacity-50 cursor-pointer disabled:cursor-default";

const MENU_ITEM_BTN =
  "flex w-full items-center gap-2 rounded-md px-2.5 py-1.5 text-left text-[12.5px] font-medium text-fg transition-colors hover:bg-hover disabled:opacity-50 cursor-pointer disabled:cursor-default";

const SEND_OFFER: CardActionOffer = { kind: "send_email", label: "Send email", outbound: true };

/** Pin this answer's chart or table to Home: kept as an Insight (it reads again as whoever opens
 *  it), then placed on your Home as a module the next time Home opens. */
function PinAnswerToHome({ answer, chart, className = UTIL_BTN }: { answer: Answer; chart?: AskChart; className?: string }) {
  const [state, setState] = useState<"idle" | "saving" | "done" | "failed">("idle");
  const table = (answer.cited ?? []).find((t) => !!t.query);
  const sql = chart?.sql || table?.query;
  if (!sql) return null;
  const title = (chart?.title || table?.about || answer.question || "Pinned answer").slice(0, 160);
  const pin = async () => {
    if (state === "saving") return;
    setState("saving");
    try {
      const created = await saveInsight({ title, question: (answer.question || "").slice(0, 2000), sql, chart: chart ? pinChartSpec(chart) : { kind: "table" } as Parameters<typeof saveInsight>[0]["chart"], schedule: "", notify: "never" });
      pinToHome({ type: chart && ["kpi", "line", "area"].includes(String(chart.kind)) ? "kpi" : "insight", insight: created.id, title });
      setState("done");
    } catch {
      setState("failed");
    }
  };
  if (state === "done") return <Link href="/" className={className}><Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden /><span>On your Home</span></Link>;
  return (
    <button type="button" onClick={() => void pin()} className={className} title={state === "failed" ? "That could not be pinned just now" : "Pin this to your Home"} data-testid="answer-pin-home">
      <Pin className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      <span>{state === "saving" ? "Pinning..." : state === "failed" ? "Try again" : "Pin to Home"}</span>
    </button>
  );
}

/** Hand the follow-up on this answer to Assist: it prepares the work and waits for you. */
function HandAnswerToAssist({ question, summary, className = UTIL_BTN }: { question: string; summary: string; className?: string }) {
  const [state, setState] = useState<"idle" | "sending" | "done" | "failed">("idle");
  const go = async () => {
    if (state === "sending") return;
    // a one-click hand-off starts a paid job: asked first (the server refuses one not confirmed)
    if (!window.confirm(ASSIST_JOB_CONFIRM)) return;
    setState("sending");
    try {
      await requestAssistJob(`Follow up on this: ${question}\n\nWhat Ask found: ${summary.slice(0, 900)}`);
      setState("done");
    } catch {
      setState("failed");
    }
  };
  if (state === "done") return <Link href="/assist?tab=working" className={className}><Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden /><span>Assist is on it</span></Link>;
  return (
    <button type="button" onClick={() => void go()} className={className} title="Assist prepares the follow-up and waits for your OK" data-testid="answer-hand-assist">
      <Workflow className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      <span>{state === "sending" ? "Handing over..." : state === "failed" ? "Try again" : "Hand to Assist"}</span>
    </button>
  );
}

/** Save this whole Ask answer (summary, charts, and SQL queries) as one Insights page. */
function SaveAsInsightsPageButton({ answer, charts, question, className = UTIL_BTN }: { answer: Answer; charts: AskChart[]; question: string; className?: string }) {
  const [state, setState] = useState<"idle" | "saving" | "saved" | "failed">("idle");
  const [problem, setProblem] = useState("");
  const items: InsightAnswerSaveItem[] = [];
  const seenSql = new Set<string>();
  for (const c of charts) {
    if (c.sql && !seenSql.has(c.sql)) {
      seenSql.add(c.sql);
      items.push({
        title: (c.title || question || "Chart").slice(0, 160),
        sql: c.sql,
        chart: pinChartSpec(c) as unknown as Record<string, unknown>,
      });
    }
  }
  for (const t of answer.cited ?? []) {
    if (t.query && !seenSql.has(t.query)) {
      seenSql.add(t.query);
      items.push({
        title: (t.about || question || "Table").slice(0, 160),
        sql: t.query,
        chart: { kind: "table" },
      });
    }
  }
  if (items.length === 0) return null;

  const save = async () => {
    if (state === "saving") return;
    setState("saving");
    setProblem("");
    try {
      await saveInsightAnswer({
        title: (question || items[0]?.title || "Saved brief").slice(0, 160),
        summary: (answer.direct_answer || "").slice(0, 4000),
        question: question.slice(0, 2000),
        items: items.slice(0, 12),
      });
      setState("saved");
    } catch (err) {
      setProblem(plainError(err));
      setState("failed");
    }
  };

  if (state === "saved") {
    return (
      <Link href="/insights" className={className} data-testid="save-insights-page-done">
        <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
        <span>Saved brief</span>
      </Link>
    );
  }
  return (
    <button
      type="button"
      onClick={() => void save()}
      disabled={state === "saving"}
      title={problem || "Save this whole answer and its live queries as a reusable brief"}
      data-testid="save-insights-page-btn"
      className={className}
    >
      <BarChart3 className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
      <span>{state === "saving" ? "Saving brief..." : state === "failed" ? "Retry save brief" : "Save as brief"}</span>
    </button>
  );
}

function SaveAnswerButton({ question, conversationId }: { question: string; conversationId?: string | null }) {
  const saved = useSaved();
  const [localOn, setLocalOn] = useState(false);
  const clean = question.trim();
  if (!clean) return null;
  const key = `q:${clean}`;
  const persisted = saved.some((s) => s.key === key);
  const on = savedUser() ? persisted : localOn;
  const href = conversationId ? `/ask?c=${encodeURIComponent(conversationId)}` : "/ask";

  return (
    <button
      type="button"
      aria-pressed={on}
      aria-label={on ? "Remove saved answer" : "Save answer"}
      title={on ? "Saved in your bookmarks" : "Save answer"}
      data-testid="answer-save-btn"
      onClick={() => {
        if (savedUser()) {
          toggleSaved({ key, kind: "question", label: clean, href });
        } else {
          setLocalOn((v) => !v);
        }
      }}
      className={`${UTIL_BTN}${on ? " border-border bg-surface-2/80 text-fg" : ""}`}
    >
      <Bookmark className={`size-3.5 shrink-0${on ? " fill-current" : ""}`} strokeWidth={2} aria-hidden />
      <span>{on ? "Saved" : "Save"}</span>
    </button>
  );
}

function PinToInsightsButton({ chart, question, className = UTIL_BTN }: { chart: AskChart; question: string; className?: string }) {
  const [state, setState] = useState<"idle" | "saving" | "pinned" | "failed">("idle");
  const [problem, setProblem] = useState("");
  if (!chart.sql) return null;

  const pin = async () => {
    if (state === "saving") return;
    setState("saving");
    setProblem("");
    try {
      await saveInsight({
        title: (chart.title || question).slice(0, 160) || "Pinned chart",
        question: question.slice(0, 2000),
        sql: chart.sql ?? "",
        chart: pinChartSpec(chart),
        schedule: "",
        notify: "never",
      });
      setState("pinned");
    } catch (err) {
      setProblem(plainError(err));
      setState("failed");
    }
  };

  if (state === "pinned") {
    return (
      <Link
        href="/insights"
        data-testid="answer-pin-insights-done"
        className={className}
      >
        <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
        <span>Pinned to charts</span>
      </Link>
    );
  }

  return (
    <div className="flex flex-col">
      <button
        type="button"
        onClick={() => void pin()}
        disabled={state === "saving"}
        data-testid="answer-pin-insights"
        className={className}
      >
        <Pin className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
        <span>{state === "saving" ? "Pinning" : "Pin to charts"}</span>
      </button>
      {state === "failed" && problem && (
        <span className="px-2.5 pb-1 text-[11.5px] text-late" role="alert">
          {problem}
        </span>
      )}
    </div>
  );
}

function SaveInstructionPanel({
  record,
  onClose,
  onSaved,
}: {
  record?: string;
  onClose: () => void;
  onSaved: (kind: "fact" | "instruction") => void;
}) {
  const [kind, setKind] = useState<"fact" | "instruction">("instruction");
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const fieldId = useId();
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const raf = window.requestAnimationFrame(() => {
      panelRef.current?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
    });
    return () => window.cancelAnimationFrame(raf);
  }, []);

  async function save() {
    if (!text.trim() || busy) return;
    setBusy(true);
    setProblem(null);
    try {
      await saveMemory({ kind, text: text.trim(), ...(record && kind === "fact" ? { records: [record] } : {}) });
      onSaved(kind);
      setText("");
      onClose();
    } catch (e) {
      setProblem(plainError(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div
      ref={panelRef}
      className="order-last mt-2 w-full space-y-2.5 rounded-xl border border-border bg-surface/80 p-3"
      data-testid="save-instruction-panel"
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <label className="block text-[12px] font-medium text-muted" htmlFor={fieldId}>
          {kind === "instruction" ? "Standing instruction (private to you)" : "Context note (private to you)"}
        </label>
        <div className="inline-flex items-center rounded-lg border border-border bg-bg p-0.5 text-[11.5px]" role="radiogroup" aria-label="Memory type">
          <button
            type="button"
            role="radio"
            aria-checked={kind === "fact"}
            onClick={() => setKind("fact")}
            className={`rounded-md px-2 py-0.5 font-medium transition-colors duration-150 cursor-pointer ${kind === "fact" ? "bg-fg text-bg" : "text-muted hover:text-fg"}`}
            data-testid="save-instruction-kind-fact"
          >
            Context note
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={kind === "instruction"}
            onClick={() => setKind("instruction")}
            className={`rounded-md px-2 py-0.5 font-medium transition-colors duration-150 cursor-pointer ${kind === "instruction" ? "bg-fg text-bg" : "text-muted hover:text-fg"}`}
            data-testid="save-instruction-kind-instruction"
          >
            Instruction
          </button>
        </div>
      </div>
      <textarea
        id={fieldId}
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={2}
        maxLength={1000}
        className="w-full rounded-lg border border-border bg-bg p-2.5 text-[13px] text-fg placeholder:text-faint transition-all duration-150 focus:border-fg/30 focus:ring-2 focus:ring-fg/10 focus:outline-none focus-visible:outline-none"
        placeholder={kind === "instruction" ? "e.g. Always show amounts in CAD first, or group by supplier" : "What you know that the records do not"}
      />
      <div className="flex items-center gap-2 text-[12.5px]">
        <button
          type="button"
          onClick={() => void save()}
          disabled={busy || !text.trim()}
          className="inline-flex h-8 items-center rounded-lg bg-fg px-3 font-medium text-bg transition-all duration-150 hover:opacity-90 active:scale-[0.97] disabled:opacity-50 cursor-pointer"
          data-testid="save-instruction-submit"
        >
          {busy ? "Saving" : "Save"}
        </button>
        <button
          type="button"
          onClick={onClose}
          className="inline-flex h-8 items-center rounded-lg px-2.5 text-muted transition-all duration-150 hover:bg-surface-2 hover:text-fg active:scale-[0.98] cursor-pointer"
        >
          Cancel
        </button>
      </div>
      {problem && <p role="alert" className="text-[12px] text-late">{problem}</p>}
    </div>
  );
}

function SqlInspectPanel({ sources }: { sources: Cited[] }) {
  const panelRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const raf = window.requestAnimationFrame(() => {
      panelRef.current?.scrollIntoView?.({ behavior: "smooth", block: "nearest" });
    });
    return () => window.cancelAnimationFrame(raf);
  }, []);

  if (sources.length === 0) return null;
  return (
    <div
      ref={panelRef}
      className="order-last mt-2 w-full space-y-2.5 rounded-xl border border-border bg-surface/80 p-3"
      data-testid="footer-sql-panel"
    >
      {sources.map((s, i) => (
        <div key={i} className="space-y-1">
          <p className="text-[11.5px] font-medium text-muted">{s.about}</p>
          <pre className="overflow-x-auto whitespace-pre-wrap rounded-lg border border-border bg-bg p-2.5 font-mono text-[11.5px] leading-5 text-fg">
            {s.query}
          </pre>
        </div>
      ))}
    </div>
  );
}

const ARTIFACT_ICON = {
  chart: BarChart3,
  table: Table2,
  document: FileText,
} as const;

function ArtifactStreamCard({
  artifact,
  active,
  onOpen,
}: {
  artifact: CanvasArtifact;
  active: boolean;
  onOpen: (artifact: CanvasArtifact) => void;
}) {
  const Icon = ARTIFACT_ICON[artifact.kind];
  return (
    <div
      data-testid="artifact-card"
      data-artifact-kind={artifact.kind}
      data-active={active ? "" : undefined}
      className="artifact-card group flex items-center gap-3.5 rounded-[14px] border px-4 py-3"
    >
      <span className="artifact-glyph" aria-hidden>
        <Icon className="size-[18px]" strokeWidth={2.2} />
      </span>
      <div className="min-w-0 flex-1">
        <p className="truncate text-[15px] leading-5 font-semibold text-fg">{artifact.title ? artifact.title[0].toUpperCase() + artifact.title.slice(1) : artifact.title}</p>
        <p className="truncate text-[13px] leading-5 text-muted">{artifact.subtitle}</p>
      </div>
      <button
        type="button"
        onClick={() => onOpen(artifact)}
        data-testid="open-side-panel"
        aria-pressed={active}
        className="btn shrink-0"
      >
        <PanelRightOpen className="size-4 shrink-0" strokeWidth={2} aria-hidden />
        <span>{active ? "Viewing in side panel" : "Open in side panel"}</span>
      </button>
    </div>
  );
}

/** The simple Ask's answer: persistent collapsible Thought process, answer body, artifact cards, Sources, and a unified horizontal action bar. */
export function SimpleAnswer({
  turnId,
  answer,
  streamed,
  charts,
  question,
  spaceLabel,
  busy,
  thinking = false,
  status,
  progress,
  onAsk,
  onDeeper,
  onRetry,
  onOpenArtifact,
  activeArtifactId,
  noteRecord,
  showNote = false,
  displayFormat,
}: {
  turnId?: string;
  answer?: Answer;
  streamed: string;
  charts?: AskChart[];
  question?: string;
  spaceLabel?: string;
  busy: boolean;
  thinking?: boolean;
  status?: string;
  progress?: ReactNode;
  onAsk?: (q: string) => void;
  onDeeper?: () => void;
  onRetry?: () => void;
  onOpenArtifact?: (artifact: CanvasArtifact) => void;
  activeArtifactId?: string | null;
  noteRecord?: string;
  showNote?: boolean;
  displayFormat?: AskDisplayFormatId;
}) {
  const viewing = useViewingAs();
  // written out from the top as it comes (``useReveal``: the reply reaches the browser whole).
  // While still in "thinking" phase without a final answer, keep any narration inside Progress rather than leaking CoT outside.
  const visibleSourceText = answer
    ? answer.direct_answer
    : thinking
      ? ""
      : withoutChartBlocks(streamed);
  const text = useReveal(visibleSourceText, busy);
  const [moreOpen, setMoreOpen] = useState(false);
  const [noteOpen, setNoteOpen] = useState(false);
  const [noteSavedKind, setNoteSavedKind] = useState<"fact" | "instruction" | null>(null);
  const [sqlOpen, setSqlOpen] = useState(false);
  const [emailBusy, setEmailBusy] = useState(false);
  const [emailDraft, setEmailDraft] = useState<EmailDraftPrepared | null>(null);
  const [emailNote, setEmailNote] = useState<string | null>(null);
  const [emailError, setEmailError] = useState<string | null>(null);
  const moreRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!moreOpen) return;
    const onPointerDown = (e: MouseEvent) => {
      if (moreRef.current && !moreRef.current.contains(e.target as Node)) setMoreOpen(false);
    };
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMoreOpen(false);
    };
    document.addEventListener("mousedown", onPointerDown);
    document.addEventListener("keydown", onKeyDown);
    return () => {
      document.removeEventListener("mousedown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown);
    };
  }, [moreOpen]);

  const cited = answer?.cited ?? [];
  const evidence = answer?.evidence ?? [];
  const n = sourceCount(cited);
  const nonSearchCited = evidence.length > 0
    ? cited.filter((t) => !!t.query || t.about !== "mail, Teams and documents")
    : cited;
  const sourcesSummaryCount = evidence.length > 0 ? evidence.length : n;
  const sourcesSummaryNoun = evidence.length > 0 ? "source" : "record";
  const served = (answer?.charts && answer.charts.length > 0 ? answer.charts : charts) ?? [];
  // no chart from the server, but rows that make one (a series over time, or a comparison): drawn here
  const derived = useMemo(() => {
    if (served.length || busy || !answer || answer.clarify || answer.assistant_unavailable) return null;
    const t = (answer.cited ?? []).find((c) => (c.rows ?? []).length >= 2 && (c.columns ?? []).length >= 2);
    return t ? chartFromRows(t.columns, t.rows, { sql: t.query, asOf: t.as_of, title: undefined }) : null;
  }, [served.length, busy, answer]);
  const activeCharts = served.length ? served : derived ? [derived] : [];
  const chartQuestion = answer?.question ?? question;
  const pinnableChart = activeCharts.find((c) => !!c.sql);
  const followUps = (answer?.follow_ups ?? []).filter((q) => typeof q === "string" && q.trim().length > 0);
  const steps = answer ? calculationSteps(answer) : [];
  const sqlSources = cited.filter((t) => !!t.query);
  const answerQuestion = (answer?.question || question || "").trim();
  const artifacts = (!busy || activeCharts.length > 0) && !answer?.clarify && !answer?.assistant_unavailable
    ? artifactsFromAnswer(answer, activeCharts, answerQuestion, turnId ?? answer?.answer_id ?? "turn")
    : [];
  const hasMdTable = useMemo(
    () =>
      !busy &&
      !!answer?.direct_answer &&
      splitTables(answer.direct_answer).some(
        (b) => b.kind === "table" && b.head.length > 0 && b.rows.length > 0,
      ),
    [busy, answer?.direct_answer],
  );
  const hasStructured =
    !busy &&
    !!answer &&
    !answer.clarify &&
    !answer.assistant_unavailable &&
    (cited.some((c) => c.columns.length > 0 && c.rows.length > 0) ||
      evidence.length > 0 ||
      activeCharts.length > 0 ||
      (answer.subjects?.length ?? 0) > 0 ||
      (answer.facts?.length ?? 0) > 0 ||
      sqlSources.length > 0 ||
      hasMdTable);

  const openEmailDraft = async () => {
    if (!answer || emailBusy) return;
    setMoreOpen(false);
    setEmailBusy(true);
    setEmailError(null);
    setEmailNote(null);
    try {
      const got = await prepareEmailDraft({
        title: (answer.question || "Workbench answer").trim(),
        summary: normalizeCurrencyTrailingZeros(answer.direct_answer || ""),
        charts: (answer.charts ?? []).length > 0 ? ((answer.charts ?? []) as unknown as Record<string, unknown>[]) : undefined,
        citations: cited
          .filter((t) => t.query)
          .map((t) => ({ label: t.about, sql: t.query, count: t.records ?? t.rows?.length ?? 0 })),
        format: (answer.charts ?? []).length > 0 ? "xlsx" : "docx",
        attach_file: false,
      });
      setEmailDraft(got);
    } catch (err) {
      setEmailError(plainError(err));
    } finally {
      setEmailBusy(false);
    }
  };

  const onEmailDone = (r: ActionResult) => {
    setEmailDraft(null);
    setEmailNote(
      r.status === "sent"
        ? "Email sent."
        : r.status === "dry_run"
          ? "Draft checked (dry run, not sent)."
          : `Email status: ${r.status}.`,
    );
  };

  const canExport = !!answer && !answer.clarify && Boolean(answer.direct_answer || cited.length > 0 || (answer.charts ?? []).length > 0);

  const briefBody = answer?.assistant_unavailable ? (
    <ErrorNotice
      message={(answer.direct_answer || "The assistant could not finish this answer.").trim()}
      tone="notice"
      onRetry={onRetry}
    />
  ) : (
    <>
      {text ? (
        <AnswerText text={text} charts={activeCharts} chartQuestion={chartQuestion} />
      ) : (
        <>
          {activeCharts.length > 0 && <AnswerCharts charts={activeCharts} question={chartQuestion} />}
          {busy && !progress && <p className="text-[13px] text-muted">{status ?? "Working on it"}</p>}
        </>
      )}
      {onOpenArtifact && artifacts.length > 0 && (
        <div className="space-y-2" data-testid="artifact-cards">
          {artifacts.map((art) => (
            <ArtifactStreamCard
              key={art.id}
              artifact={art}
              active={activeArtifactId === art.id}
              onOpen={onOpenArtifact}
            />
          ))}
        </div>
      )}
      {answer && (answer.work_items ?? []).length > 0 && <WorkItems groups={answer.work_items ?? []} />}
      {busy && !progress && text && status && <p className="text-[12px] text-muted">{status}</p>}
      {answer && (answer.attachments ?? []).length > 0 && <AttachmentNotes items={answer.attachments ?? []} />}
      {answer && (answer.not_found ?? []).length > 0 && (
        <ul className="space-y-1 text-[13px] text-muted" data-testid="simple-gaps">
          {(answer.not_found ?? []).map((g, i) => (
            <li key={i}>
              Not on record: {g.what} (would be kept in {g.where_it_would_live}).
            </li>
          ))}
        </ul>
      )}
      {answer && <DefinitionLines definitions={answer.definitions ?? []} testId="simple-definitions" />}
      {answer && evidence.length > 0 && (
        <section className="space-y-2 pt-1" aria-label="Chain of custody" data-testid="chain-of-custody">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <p className="inline-flex items-center gap-1.5 text-[11.5px] font-semibold uppercase tracking-[0.04em] text-muted">
              <ShieldCheck className="size-3.5 shrink-0 text-ok" strokeWidth={2} aria-hidden />
              <span>Chain of custody</span>
              <span className="num font-normal text-faint">· {plural(evidence.length, "source")}</span>
            </p>
          </div>
          <EvidenceList items={evidence} />
        </section>
      )}
      {answer?.inspect && answer.inspect.status !== "not_checked" && <InspectLine inspect={answer.inspect} />}
      {answer && (((answer.coverage ?? []).length > 0 || (answer.untraced ?? []).length > 0 || (answer.working ?? []).length > 0 || steps.length > 0 || !!answer.check) || (evidence.length === 0 ? cited.length > 0 : (nonSearchCited.length > 0 || (answer.coverage ?? []).length > 0 || (answer.cited_more ?? 0) > 0))) && (
        <div className="flex flex-wrap items-start gap-x-2 gap-y-1.5 pt-0.5" data-testid="simple-provenance">
          {((answer.coverage ?? []).length > 0 || (answer.untraced ?? []).length > 0 || (answer.working ?? []).length > 0 || steps.length > 0 || !!answer.check) && (() => {
            const cov = answer.coverage ?? [];
            const untraced = answer.untraced ?? [];
            const working = answer.working ?? [];
            const chk = answer.check;
            const foundCount = evidence.length > 0 ? evidence.length : (n > 0 ? n : cov.reduce((acc, p) => acc + (p.found ?? 0), 0));
            const flagged = chk?.status === "flagged" || chk?.status === "disagrees" || untraced.length > 0;
            const label = chk?.status === "checked"
              ? "Verified"
              : chk?.status === "repaired"
                ? "Verified (corrected)"
                : flagged
                  ? "Needs review"
                  : steps.length > 0
                    ? "How this was calculated"
                    : "Read summary";
            const secs = chk?.seconds != null && Math.round(chk.seconds) >= 1 ? `${Math.round(chk.seconds)}s` : null;
            const parts = [label, foundCount > 0 ? plural(foundCount, "source") : null, secs].filter(Boolean);
            return (
              <details className="group rounded-xl border border-transparent transition-all duration-150 open:w-full open:border-border open:bg-surface/55" data-testid="simple-verification">
                <summary className="inline-flex h-7 cursor-pointer list-none items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg group-open:w-full group-open:rounded-xl group-open:border-transparent group-open:px-3 group-open:py-2 group-open:hover:bg-hover/60 [&::-webkit-details-marker]:hidden">
                  {flagged ? (
                    <ShieldAlert className="size-3.5 shrink-0 text-risk" strokeWidth={2} aria-hidden />
                  ) : (
                    <ShieldCheck className="size-3.5 shrink-0 text-ok" strokeWidth={2} aria-hidden />
                  )}
                  <span className="tabular-nums">{parts.join(" · ")}</span>
                  <ChevronRight className="ml-0.5 size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:ml-auto group-open:rotate-90" strokeWidth={2} aria-hidden />
                </summary>
                <div className="space-y-3.5 border-t border-border/60 px-4 py-3.5 text-[13.5px] leading-5">
                  {chk && (
                    <p className="text-fg" data-testid="simple-check">{checkLine(chk)}</p>
                  )}
                  {steps.some((st) => !working.includes(st)) && (
                    <div className="space-y-1" data-testid="how-calculated-steps">
                      <p className="proof-label">How this was calculated</p>
                      <ol className="list-decimal space-y-1 pl-5 text-fg">
                        {steps.filter((st) => !working.includes(st)).map((step, i) => <li key={i}>{step}</li>)}
                      </ol>
                    </div>
                  )}
                  {working.length > 0 && (
                    <div className="space-y-1.5">
                      <p className="proof-label">Figures checked against the rows read</p>
                      <Proof lines={working} testId="simple-working" />
                    </div>
                  )}
                  {sqlSources.some((src) => !groupWorking(working).groups.some((g) => g.sql === (src.query ?? "").trim())) && (
                    <details className="text-[13.5px]" data-testid="how-calculated-sql">
                      <summary className="cursor-pointer font-medium text-muted hover:text-fg">
                        Inspect SQL ({sqlSources.length})
                      </summary>
                      <div className="mt-1.5 space-y-2">
                        {sqlSources.map((s, i) => (
                          <div key={i} className="space-y-0.5">
                            <p className="text-[11px] text-muted">{s.about}</p>
                            <pre className="overflow-x-auto whitespace-pre-wrap rounded-lg bg-surface-2 p-3 font-mono text-[12.5px] leading-5">{s.query}</pre>
                          </div>
                        ))}
                      </div>
                    </details>
                  )}
                  {cov.length > 0 && (
                    <div className="space-y-1" data-testid="simple-coverage">
                      <p className="proof-label">What was read</p>
                      <ul className="space-y-1 text-fg">
                        {cov.map((p, i) => (
                          <li key={i} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 border-t border-border/60 pt-1 first:border-0 first:pt-0">
                            <span className="min-w-0">
                              {p.part}
                              {p.period ? <span className="text-muted"> ({p.period})</span> : ""}
                            </span>
                            <span className="shrink-0 text-[12px] text-muted tabular-nums">{partLine(p)}</span>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                  {untraced.length > 0 && (
                    <p className="text-[12px] text-risk" data-testid="simple-untraced">Not traced to a record: {untraced.join(", ")}.</p>
                  )}
                </div>
              </details>
            );
          })()}
          {(evidence.length === 0 ? cited.length > 0 : (nonSearchCited.length > 0 || (answer.coverage ?? []).length > 0 || (answer.cited_more ?? 0) > 0)) && (
            <details className="group open:w-full" data-testid="simple-sources">
              <summary className="inline-flex h-7 cursor-pointer list-none items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg [&::-webkit-details-marker]:hidden">
                <ChevronRight className="size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:rotate-90" strokeWidth={2} aria-hidden />
                <span>
                  {evidence.length > 0
                    ? `Data tables & SQL (${plural(nonSearchCited.length || sourcesSummaryCount, nonSearchCited.length ? "table" : sourcesSummaryNoun)})`
                    : `Sources (${plural(sourcesSummaryCount, sourcesSummaryNoun)})`}
                </span>
              </summary>
              <div className="space-y-3 pt-2.5 pb-2 pl-2">
                <SourcesCoverage coverage={answer.coverage ?? []} notFound={answer.not_found ?? []} />
                {nonSearchCited.map((t, i) => (
                  <CitedSource key={i} t={t} />
                ))}
                {(answer.cited_more ?? 0) > 0 && <p className="text-[12px] text-muted" data-testid="simple-sources-more">{plural(answer.cited_more ?? 0, "more result")} read, not listed here.</p>}
              </div>
            </details>
          )}
        </div>
      )}
      {answer && (answer.drafts ?? []).length > 0 && <AskDrafts drafts={answer.drafts ?? []} record={null} />}
      {answer && (answer.proposals ?? []).length > 0 && <ProposalCards proposals={answer.proposals} />}
      {answer && (answer.documents ?? []).length > 0 && (
        <ul className="space-y-1 text-[13px]" data-testid="simple-documents">
          {(answer.documents ?? []).map((d) => (
            <li key={d.download_url}>
              <div className="flex flex-wrap items-center gap-2">
                <a className="font-medium text-fg underline decoration-border-strong underline-offset-4 transition-colors hover:decoration-fg" href={d.download_url} download={d.name}>
                  {d.name}
                </a>
                <span className="text-muted">{Math.max(1, Math.round(d.size / 1024))} KB</span>
                <AskDocumentSharePointButton name={d.name} downloadUrl={d.download_url} />
              </div>
              {(d.changes ?? []).length > 0 && (
                <div className="mt-1 border-l border-border pl-3" data-testid="document-changes">
                  <p className="text-muted">
                    {(d.changes ?? []).length === 1 ? "1 change" : `${(d.changes ?? []).length} changes`} from the original
                  </p>
                  <ol className="space-y-1">
                    {(d.changes ?? []).map((c, i) => (
                      <li key={i}>
                        <span className="text-muted">{c.field}: </span>
                        {c.before && <del className="text-late">{c.before}</del>}
                        {c.before && c.after && " "}
                        {c.after && <ins className="text-ok no-underline">{c.after}</ins>}
                      </li>
                    ))}
                  </ol>
                </div>
              )}
            </li>
          ))}
        </ul>
      )}
      {answer && (answer.prepared ?? []).length > 0 && <PreparedChanges ids={answer.prepared ?? []} />}
      {answer && !answer.clarify && !answer.assistant_unavailable && followUps.length > 0 && (
        <section className="space-y-2" aria-label="Ask next" data-testid="simple-follow-ups">
          <p className="proof-label">Ask next</p>
          <div className="flex flex-wrap gap-1.5">
            {followUps.map((q) => (
              <button
                key={q}
                type="button"
                onClick={() => onAsk?.(q)}
                disabled={!onAsk}
                className="inline-flex min-h-7 max-w-full items-center gap-1.5 rounded-xl border border-border bg-surface/65 px-3 py-1.5 text-left text-[12.5px] text-muted transition-all duration-150 hover:border-border-strong hover:bg-surface hover:text-fg active:scale-[0.99] disabled:cursor-default disabled:opacity-60 cursor-pointer"
              >
                <CornerDownRight className="size-3 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                <span className="truncate">{q}</span>
              </button>
            ))}
          </div>
        </section>
      )}
    </>
  );

  return (
    <article className="min-w-0 space-y-4 [overflow-wrap:anywhere]" aria-busy={busy} data-testid="simple-answer">
      {progress}
      {hasStructured && answer ? (
        <AskDisplaySwitcher
          answer={answer}
          title={answerQuestion || undefined}
          defaultView={displayFormat ?? "brief"}
          briefContent={briefBody}
          hideBriefExportActions
        />
      ) : (
        briefBody
      )}
      {answer && !answer.assistant_unavailable && (
        <footer className="ask-footer-bar flex flex-wrap items-center gap-1 border-t border-border/60 pt-2.5" data-testid="simple-answer-footer">
          {!answer.clarify && (
            <CopyMarkdownButton answer={answer} question={answerQuestion} className={UTIL_BTN} />
          )}
          {!answer.clarify && (
            <ReadAloudButton answer={answer} question={answerQuestion} className={UTIL_BTN} />
          )}
          {!answer.clarify && (
            <SaveAnswerButton question={answerQuestion} conversationId={answer.conversation_id} />
          )}
          {/* owner 12-02: the real output actions sit on the answer (no command menu) */}
          {!answer.clarify && canExport && (
            <ExcelExportButton
              title={answer.question || "Workbench answer"}
              label="Export to Excel"
              className={UTIL_BTN}
              req={() => ({
                title: answer.question || "Workbench answer",
                summary: answer.direct_answer || "",
                tables: cited.map((t) => ({
                  title: t.about,
                  columns: t.columns,
                  rows: t.rows,
                  sql: t.query ?? null,
                  as_of: t.as_of ?? null,
                  total_rows: t.records,
                  records: t.records,
                  truncated: t.rows.length < t.records,
                })),
                charts: answer.charts ?? [],
              })}
            />
          )}
          {!answer.clarify && onAsk && answerQuestion && (
            <button
              type="button"
              onClick={() => onAsk("Make a Word document (.docx) from your last answer, with its figures, tables and sources.")}
              data-testid="make-document-btn"
              className={UTIL_BTN}
            >
              <FileText className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>Make a document</span>
            </button>
          )}
          {!answer.clarify && canExport && !viewing && (
            <button
              type="button"
              onClick={() => void openEmailDraft()}
              disabled={emailBusy}
              data-testid="email-draft-btn"
              className={UTIL_BTN}
            >
              <Mail className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
              <span>{emailBusy ? "Drafting" : "Draft follow-up email"}</span>
            </button>
          )}
          {!answer.clarify && answerQuestion && (
            <AskSchedulePopover question={answerQuestion} spaceLabel={spaceLabel} />
          )}
          {!answer.clarify && (
            <div ref={moreRef} className="relative inline-flex items-center">
              <button
                type="button"
                onClick={() => setMoreOpen((v) => !v)}
                aria-haspopup="menu"
                aria-expanded={moreOpen}
                data-testid="answer-more-actions"
                className={`${UTIL_BTN}${moreOpen ? " border-border bg-surface-2 text-fg" : ""}`}
              >
                <Ellipsis className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>More</span>
              </button>
              {moreOpen && (
                <div
                  role="menu"
                  data-testid="answer-more-menu"
                  className="absolute bottom-full left-0 z-30 mb-1.5 flex w-52 flex-col gap-0.5 rounded-xl border border-border bg-raised p-1 shadow-pop"
                >
                  {pinnableChart && (
                    <PinToInsightsButton chart={pinnableChart} question={answerQuestion || "Pinned chart"} className={MENU_ITEM_BTN} />
                  )}
                  <PortToChartsButton answer={answer} chart={pinnableChart} question={answerQuestion} className={MENU_ITEM_BTN} />
                  <SaveAsInsightsPageButton answer={answer} charts={activeCharts} question={answerQuestion} className={MENU_ITEM_BTN} />
                  <PinAnswerToHome answer={answer} chart={pinnableChart} className={MENU_ITEM_BTN} />
                  {answerQuestion && (
                    <HandAnswerToAssist question={answerQuestion} summary={answer.direct_answer || ""} className={MENU_ITEM_BTN} />
                  )}
                  <PortToSwitchButton answer={answer} question={answerQuestion} className={MENU_ITEM_BTN} />
                  {(showNote || sqlSources.length > 0 || onDeeper) && (
                    <div className="my-1 border-t border-border/70" />
                  )}
                  {showNote && (
                    <button
                      type="button"
                      onClick={() => {
                        setNoteOpen((v) => !v);
                        setNoteSavedKind(null);
                        setMoreOpen(false);
                      }}
                      data-testid="save-instruction-open"
                      className={MENU_ITEM_BTN}
                    >
                      <StickyNote className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                      <span>{noteOpen ? "Hide note" : "Add note"}</span>
                    </button>
                  )}
                  {sqlSources.length > 0 && (
                    <button
                      type="button"
                      onClick={() => {
                        setSqlOpen((v) => !v);
                        setMoreOpen(false);
                      }}
                      data-testid="footer-inspect-sql"
                      className={MENU_ITEM_BTN}
                    >
                      <Code2 className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                      <span>{sqlOpen ? "Hide SQL" : "Inspect SQL"}</span>
                    </button>
                  )}
                  {onDeeper && (
                    <button
                      type="button"
                      onClick={() => {
                        setMoreOpen(false);
                        onDeeper();
                      }}
                      className={MENU_ITEM_BTN}
                      title="Takes longer and uses deeper analysis"
                    >
                      <Brain className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                      <span>Deep research</span>
                    </button>
                  )}
                </div>
              )}
            </div>
          )}
          {noteSavedKind && !noteOpen && (
            <span role="status" className="px-1.5 text-[12px] text-ok" data-testid="save-instruction-status">
              {noteSavedKind === "instruction"
                ? "Instruction saved for Ask, briefs and Assist."
                : "Context note saved for Ask, briefs and Assist."}
            </span>
          )}
          {emailNote && <span className="px-1.5 text-[12px] text-muted" data-testid="email-draft-done">{emailNote}</span>}
          {emailError && <span className="px-1.5 text-[12px] text-late" role="alert">{emailError}</span>}
          <div className="ml-auto flex items-center gap-1">
            <Feedback answerId={answer.answer_id} />
          </div>
          {noteOpen && showNote && (
            <SaveInstructionPanel
              record={noteRecord}
              onClose={() => setNoteOpen(false)}
              onSaved={(k) => setNoteSavedKind(k)}
            />
          )}
          {sqlOpen && sqlSources.length > 0 && <SqlInspectPanel sources={sqlSources} />}
          {emailDraft && (
            <ActionDialog
              card={{ id: emailDraft.card_id, subject: { label: emailDraft.subject } }}
              offer={SEND_OFFER}
              onClose={() => setEmailDraft(null)}
              onDone={onEmailDone}
            />
          )}
        </footer>
      )}
    </article>
  );
}

function artifactTypeFromFilename(name: string): ArtifactBadgeType {
  const lower = name.toLowerCase();
  if (lower.endsWith(".xlsx") || lower.endsWith(".csv")) return "Sheet";
  if (lower.endsWith(".pptx")) return "Slides";
  return "Doc";
}

function AskDocumentSharePointButton({ name, downloadUrl }: { name: string; downloadUrl: string }) {
  const [open, setOpen] = useState(false);
  const [folders, setFolders] = useState<SharePointFolderInfo[]>([]);

  const handleOpen = () => {
    setOpen(true);
    if (folders.length === 0) {
      getSharePointFolders()
        .then((res) => setFolders(res.folders ?? []))
        .catch(() => setFolders([]));
    }
  };

  const fileIdMatch = downloadUrl.match(/\/api\/instruct\/files\/(f_[0-9a-f]{24})/);
  const artifact: GalleryArtifact = {
    id: fileIdMatch?.[1] ?? downloadUrl,
    title: name.replace(/\.(docx|xlsx|pptx|pdf|csv)$/i, ""),
    type: artifactTypeFromFilename(name),
    subtitle: "Generated in Ask",
    subtitleParts: ["Generated in Ask"],
    date: new Date().toISOString(),
    href: downloadUrl,
    openLabel: "Download",
    sourceKind: "chat",
  };

  return (
    <>
      <button
        type="button"
        onClick={handleOpen}
        data-testid="ask-doc-save-sharepoint"
        className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
      >
        <FolderUp className="size-3 shrink-0" strokeWidth={2} aria-hidden />
        Save to SharePoint
      </button>
      {open && (
        <SharePointUploadPopover
          artifact={artifact}
          folders={folders}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
}
