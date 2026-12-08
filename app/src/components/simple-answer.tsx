"use client";

import dynamic from "next/dynamic";
import { ArrowRight, BarChart3, Bookmark, Brain, Check, ChevronRight, Code2, Copy, CornerDownRight, Download, Ellipsis, FileText, FolderUp, ListChecks, Mail, PanelRightOpen, Pin, ShieldAlert, ShieldCheck, StickyNote, Table2, Workflow } from "@/lib/icons";
import { pinToHome } from "@/lib/home-pins";
import { tableToMarkdown } from "@/lib/ask-port";
import { CopyMarkdownButton, PortToChartsButton, PortToSwitchButton, ReadAloudButton, ShareAnswerButton } from "./ask-answer-actions";
import { AskDisplaySwitcher, extractAllTables } from "./ask-display-switcher";
import { deduplicateEvidence, summarizeEvidenceGroups } from "./evidence-list";
import { TableScrollCue } from "./table-scroll-cue";
import { AnswerSources, citationMarks, orderSources, StatusLine, statusOf, type Source } from "./answer-sources";
import { CiteScope, splitCites, CiteMarks } from "@/lib/citations";
import { parseStructuredOptions, StructuredOptionsCards } from "./answer-parts";
import type { AskDisplayFormatId } from "@/lib/ask-commands";
import { amountColumns, groupAmountCell, colLabel, formatCellValue, groupWorking, isIdColumn, isMonthStartColumn, isRecordNumber, Proof, RecordCell } from "@/components/answer-format";
import Link from "next/link";
import { Fragment, useEffect, useId, useMemo, useRef, useState, type ReactNode } from "react";
import { formatDate, plural, safeHref } from "@/lib/format";
import { useReveal } from "@/lib/reveal";
import { parseMarkdown } from "@/lib/markdown";
import { savedUser, toggleSaved, useSaved } from "@/lib/saved";
import type { ActionResult, Answer, CardActionOffer, EmailDraftPrepared, StatementRead } from "@/lib/types";
import { ASSIST_JOB_CONFIRM, getSharePointFolders, prepareEmailDraft, readStatement, requestAssistJob, saveInsight, saveInsightAnswer, saveMemory, type InsightAnswerSaveItem, type SharePointFolderInfo } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { fileName, saveCsv, toCsv } from "@/components/charts/export";
import { ShowWork } from "./query-work";
import { ActionDialog } from "./card-actions";
import { ExcelExportButton } from "./excel-export-button";
import { DefinitionLines } from "./definition-lines";
import { conditionsClause, listed, windowsOf } from "@/lib/plain-working";
import { AnswerCharts, pinChartSpec, type AskChart, withoutChartBlocks } from "./answer-chart";
import { AskDrafts, AttachmentNotes } from "./ask-drafts";
import { AskSchedulePopover } from "./ask-schedule-popover";
import { WorkItems } from "./work-items";
import { AnswerExtras, hasExtras } from "./answer-extras";
import { Feedback } from "./feedback";
import { PreparedChanges } from "./prepared-change";
import { ProposalCards } from "./proposal-cards";
import type { ArtifactBadgeType, GalleryArtifact } from "./artifacts/artifacts-studio";
import { ErrorNotice } from "./ui/notice";
import { useViewingAs } from "./view-as";
import { useAuth } from "@/components/auth";
import { checkedLine } from "@/lib/checked";
import { isOpsReader } from "@/components/shell-access";
import { cn } from "@/lib/cn";
import { inlines, splitTables, type Segment } from "@/lib/markdown";
export { splitTables, type Segment };
import { Inlines, RichText, checked, normalizeCurrencyTrailingZeros } from "./rich-text";
import { recordIndexKeys } from "@/lib/record-match";
import { artifactsFromAnswer, filterHiddenTableColumns, knownAnswerRecords, type CanvasArtifact, type Cited } from "./ask-answer-helpers";
import { reportHref } from "@/lib/api";
export { reportHref };
export { artifactsFromAnswer, knownAnswerRecords, type CanvasArtifact, type Cited };

const SharePointUploadPopover = dynamic(() =>
  import("./artifacts/sharepoint-upload-popover").then((m) => m.SharePointUploadPopover),
);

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

function Table({ head: rawHead, rows: rawRows, caption, written = false, exportTitle, sql, asOf, totalRows, truncated, knownRecords }: {
  head: string[]; rows: (string | null)[][]; caption?: ReactNode; written?: boolean;
  exportTitle?: string; sql?: string | null; asOf?: string | null;
  totalRows?: number | null; truncated?: boolean;
  knownRecords?: ReadonlySet<string>;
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
  const amountCols = useMemo(() => (written ? amountColumns(head, rows) : head.map(() => false)), [head, rows, written]);
  const cell = (raw: string, j: number): ReactNode => {
    const cites = splitCites(raw);
    if (cites.marks.length > 0) return <>{cell(cites.text, j)}<CiteMarks marks={cites.marks} /></>;
    const text = raw;
    const cleanVal = text.replace(/\*\*/g, "").trim();
    const canLinkCell =
      ids[j] &&
      isRecordNumber(text) &&
      (!written || !knownRecords || recordIndexKeys(cleanVal).some((k) => knownRecords.has(k)));
    if (canLinkCell) {
      return <RecordCell value={cleanVal} kind={labels[j]} />;
    }
    return written
      ? amountCols[j]
        ? <Inlines xs={inlines(groupAmountCell(text))} />
        : text.includes("\n")
        ? text.split("\n").map((part, k) => <Fragment key={k}>{k > 0 && <br />}<Inlines xs={inlines(part)} /></Fragment>)
        : <Inlines xs={inlines(text)} />
      : checked(formatCellValue(text, head[j], { monthOnly: monthCols[j] }));
  };
  // a long table shows its first rows and "Show all N rows" opens the rest
  const [all, setAll] = useState(false);
  const [copiedTable, setCopiedTable] = useState(false);
  // the "Copied" reset timer is cleared on unmount: a state update after the table is gone
  // is a React error (and fails the app test run once the test environment is torn down)
  const copiedTimer = useRef<number | null>(null);
  useEffect(() => () => { if (copiedTimer.current !== null) window.clearTimeout(copiedTimer.current); }, []);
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
      if (copiedTimer.current !== null) window.clearTimeout(copiedTimer.current);
      copiedTimer.current = window.setTimeout(() => { copiedTimer.current = null; setCopiedTable(false); }, 1800);
    } catch {
      // ignore clipboard errors
    }
  };
  const compact = head.length >= 6;
  const cellPad = compact ? "px-2.5 py-2" : "px-3 py-2.5";
  const headPad = compact
    ? "px-2.5 py-2 text-[13.5px] leading-tight whitespace-normal align-bottom"
    : "px-3 py-2.5 text-[13.5px] whitespace-nowrap";
  const hasFooterRow = rows.length > FIRST_ROWS || !written;
  return (
    <div className="ask-table-editorial group/table relative my-4 min-w-0 max-w-full">
      {rows.length > 0 && (
        <button
          type="button"
          onClick={() => void copyTable()}
          data-testid="table-copy-md-btn"
          aria-label={copiedTable ? "Copied table" : "Copy table"}
          title={copiedTable ? "Copied" : "Copy table"}
          className="absolute top-1.5 right-1 z-10 inline-flex h-7 items-center gap-1 rounded-md border border-border/70 bg-bg/95 px-2 text-[11.5px] font-medium text-muted opacity-0 shadow-2xs transition-opacity duration-150 hover:border-border-strong hover:text-fg focus-visible:opacity-100 group-hover/table:opacity-100 group-focus-within/table:opacity-100 cursor-pointer"
        >
          {copiedTable ? (
            <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
          ) : (
            <Copy className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
          )}
          <span className="sr-only sm:not-sr-only">{copiedTable ? "Copied" : "Copy"}</span>
        </button>
      )}
      <TableScrollCue className="table-scroll max-w-full overflow-x-auto">
        <table
          data-dense={compact ? "true" : undefined}
          className={`answer-table w-full border-collapse [overflow-wrap:normal] text-[15px] leading-[1.5]`}
        >
          {caption && <caption className="pb-2 text-left text-[12.5px] text-muted">{caption}</caption>}
          <thead>
            <tr className="border-b border-border">
              {head.map((h, i) => (
                <th
                  key={i}
                  className={`${headPad} first:pl-0 last:pr-0 font-semibold text-ink-2 ${right[i] ? "text-right" : "text-left"}`}
                >
                  {written ? <Inlines xs={inlines(h)} /> : labels[i]}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {shown.map((r, i) => (
              <tr key={i} className="border-b border-border/55 transition-colors last:border-0 hover:bg-hover/40">
                {head.map((_, j) => {
                  const raw = (r[j] ?? "").replace(/\*\*/g, "").trim();
                  const nowrap = right[j] || NOWRAP_CELL.test(raw);
                  const flow = nowrap
                    ? " whitespace-nowrap"
                    : compact
                      ? " min-w-[140px] max-w-[260px] whitespace-normal break-words"
                      : " min-w-[180px] whitespace-normal";
                  return (
                    <td
                      key={j}
                      className={`${cellPad} first:pl-0 last:pr-0 align-top tabular-nums${right[j] ? " text-right" : ""}${flow}`}
                    >
                      {cell(r[j] ?? "", j)}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </TableScrollCue>
      {rows.length > 0 && hasFooterRow && (
        <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1">
          {rows.length > FIRST_ROWS && (
            <button
              type="button"
              className="mr-1 cursor-pointer text-[12px] font-medium text-muted underline decoration-border-strong underline-offset-4 hover:text-fg hover:decoration-fg"
              aria-expanded={all}
              onClick={() => setAll((a) => !a)}
            >
              {all ? "Show fewer rows" : `Show all ${rows.length.toLocaleString("en-US")} rows`}
            </button>
          )}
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

const FRIENDLY_SOURCE_NAMES: Record<string, string> = {
  graph_mail: "Outlook mail",
  mail: "Outlook mail",
  emails: "Outlook mail",
  original: "Original documents",
  originals: "Original documents",
  teams_messages: "Microsoft Teams",
  graph_teams: "Microsoft Teams",
  sharepoint_files: "SharePoint files",
  sharepoint: "SharePoint files",
  purchase_orders: "Purchase orders",
  sales_orders: "Sales orders",
  sales_invoices: "Sales invoices",
  sales_invoice_lines: "Sales invoice lines",
  ap_invoices: "Sage AP invoices",
  ar_invoices: "Sage AR invoices",
  sage_ap_invoices: "Sage AP invoices",
  sage_ar_invoices: "Sage AR invoices",
  supplier_balances: "Supplier balances",
};

/** Humanize raw SQL table/view names (e.g. "graph_mail" -> "Outlook mail", "sales_invoice_lines" -> "Sales invoice lines"). */
export function humanizeSourceName(raw: string): string {
  // "Read: staff" (a coverage part) names the same thing as "staff"
  const trimmed = raw.trim().replace(/^read:\s*/i, "").replace(/^["']|["']$/g, "");
  if (!trimmed) return "";
  const bare = trimmed.includes(".") ? trimmed.split(".").pop() ?? trimmed : trimmed;
  const key = bare.toLowerCase().replace(/\s+/g, "_");
  if (FRIENDLY_SOURCE_NAMES[key]) return FRIENDLY_SOURCE_NAMES[key];
  if (/^[a-z0-9_]+$/i.test(bare) && (bare.includes("_") || bare === bare.toLowerCase())) {
    return colLabel(bare);
  }
  // a name read in words ("supplier invoices"): sentence case, as every other label
  return /^[a-z]/.test(trimmed) ? trimmed[0].toUpperCase() + trimmed.slice(1) : trimmed;
}

/** Strip internal "(no window recorded by the read)" filler from coverage period labels. */
export function cleanCoveragePeriod(period?: string | null): string | null {
  if (!period) return null;
  const cleaned = period
    .replace(/\(\s*no window recorded by the read\s*\)/gi, "")
    .replace(/\bno window recorded by the read\b/gi, "")
    .replace(/^[\s;,:–—-]+|[\s;,:–—-]+$/g, "")
    .replace(/\s*;\s*;\s*/g, "; ")
    .replace(/\s{2,}/g, " ")
    .trim();
  return cleaned || null;
}

const RAW_SQL_FRAGMENT_RE =
  /\b(?:ILIKE|LIKE|SIMILAR\s+TO|COALESCE|TO_JSONB|DATE_TRUNC|AT\s+TIME\s+ZONE|IS\s+NOT\s+TRUE|IS\s+TRUE|IS\s+NOT\s+NULL|IS\s+NULL|SELECT|FROM|WHERE|CAST)\b|ARRAY\s*\[|ANY\s*\(|::[a-z_]+|->>|->|<>|'%[^']*%'|\b[a-z]{1,4}\.[a-z_]+\b|\(\s*pilot\s*\)|\bis_test\b/i;


/** True when an untraced entry is only a benign arithmetic count/sum/year/percentage rather than a genuine grounding conflict. */
function isBenignUntracedEntry(item: string): boolean {
  const s = item.trim();
  if (!s) return true;
  if (/^(?:19|20)\d{2}$/.test(s)) return true; // calendar year
  if (/^\d{1,3}$/.test(s)) return true; // small count/ordinal
  if (/^[+-]?\d+(?:\.\d+)?%$/.test(s)) return true; // derived percentage
  if (/\b(?:total|subtotal|sum|count|net|combined|average|avg|diff(?:erence)?|days?|months?|weeks?|years?|rows?|items?|orders?|invoices?|lines?)\b/i.test(s)) {
    return true;
  }
  return false;
}

/** Coverage rows and missing/uncaptured coverage summary shown inside the expandable Sources panel (GG2). */
function SourcesCoverage({ coverage, notFound }: { coverage: NonNullable<Answer["coverage"]>; notFound: NonNullable<Answer["not_found"]> }) {
  if (coverage.length === 0 && notFound.length === 0) return null;
  return (
    <div className="space-y-1.5 rounded-lg border border-border/70 bg-surface/50 px-3 py-2 text-[12px]" data-testid="sources-coverage">
      <p className="proof-label">Coverage</p>
      {coverage.length > 0 && (
        <ul className="space-y-1 text-fg">
          {coverage.map((p, i) => {
            const period = cleanCoveragePeriod(p.period);
            return (
              <li key={i} className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-0.5 border-t border-border/60 pt-1 first:border-0 first:pt-0">
                <span className="min-w-0">
                  {partName(p)}
                  {period ? <span className="text-muted"> ({period})</span> : null}
                </span>
                <span className="shrink-0 text-muted tabular-nums">{partLine(p)}</span>
              </li>
            );
          })}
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
export function partLine(p: { reads?: number; found?: number; matched?: number | null; more?: boolean | null }): string {
  if (!p.reads) return "not read";
  const found = p.found ?? 0;
  if (p.more) {
    // a search read only some of what matched: what was read, never the page size as a count
    const read = `${found.toLocaleString()} read`;
    return p.matched != null && p.matched > found ? `${read}; at least ${p.matched.toLocaleString()} match` : `${read}; more match`;
  }
  return found ? `${found.toLocaleString()} found` : "nothing found";
}

/** A name inside a sentence: lower-case first letter, unless it is a proper name or an
 * acronym ("Sage 300 invoices", "PO lines", "Outlook mail" stay as they are). */
export function midName(n: string): string {
  if (!n || /^[A-Z]{2}/.test(n) || /^(?:Outlook|Microsoft|SharePoint|Sage|Business Central|Portal|FileMaker|Mission Control|Teams)\b/.test(n)) return n;
  return n[0].toLowerCase() + n.slice(1);
}

/** A coverage part as people name it: its business views in words ("Sales invoice lines",
 * "Customer balances"), never a table name or the "Read:" prefix. */
export function partName(p: { part: string; sources?: readonly string[] | null }): string {
  const views = (p.sources ?? []).filter(Boolean);
  if (views.length === 0) return humanizeSourceName(p.part);
  const names = [...new Set(views.map((v) => humanizeSourceName(v)).filter(Boolean))];
  return listed(names.map((n, i) => (i === 0 ? n : midName(n))));
}

/** The second check of the answer against the records (Ask plan A4), in one line: what it found and how long it took;
 * a claim it still disagrees with is written under the answer itself. */
/** The answer's figures read again with no model call (server ``ask_inspect``): the one
 * "Checked: ..." line for everyone, marked by what it found (a figure no read holds: a
 * warning; a disagreement: a problem; else a tick); the figures it could not find
 * in any read, and those worked out from two values read, each named once; each check with
 * its figures for an Advanced reader. */
export function InspectLine({ inspect }: { inspect: NonNullable<Answer["inspect"]> }) {
  const { state } = useAuth();
  const advanced = state.status === "signed-in" && isOpsReader(state.me);
  const bad = inspect.status === "disagrees";
  const workedOut = inspect.worked_out ?? [];
  const notFound = inspect.not_found ?? [];
  // a tick when nothing the check found is wrong or missing (a figure worked out from two
  // values read is said, not warned of); a line from before the figures were sorted warns
  // when it is partial
  const ok = !bad && notFound.length === 0 && (Array.isArray(inspect.not_found) || inspect.status === "agrees");
  // a turn kept before the figures had their own lists named them in its line and again in
  // a detail line: a detail line whose list the line already says is not said twice
  const detail = (inspect.detail ?? []).filter((d) => {
    const list = d.includes(": ") ? d.slice(d.indexOf(": ") + 2).trim() : "";
    return !(list && inspect.plain.includes(list));
  });
  return (
    <div className="space-y-1 text-body" data-testid="simple-inspect" data-status={inspect.status}>
      <p className={cn("flex items-start gap-1.5", bad ? "text-risk" : "text-fg")}>
        {ok ? (
          <ShieldCheck className="mt-1 size-3.5 shrink-0 text-ok" strokeWidth={2} aria-hidden />
        ) : (
          <ShieldAlert className={cn("mt-1 size-3.5 shrink-0", bad ? "text-late" : "text-risk")} strokeWidth={2} aria-hidden data-testid="simple-inspect-warning" />
        )}
        <span>{inspect.plain}</span>
      </p>
      {notFound.length > 0 && (
        <p className="pl-5 text-fg tabular-nums" data-testid="simple-inspect-not-found">
          Not found in any read: {notFound.join(", ")}. Check {notFound.length === 1 ? "it" : "them"} in the data tables below.
        </p>
      )}
      {workedOut.length > 0 && (
        <p className="pl-5 text-fg tabular-nums" data-testid="simple-inspect-worked-out">
          Worked out from other figures in the answer: {workedOut.join("; ")}.
        </p>
      )}
      {advanced && detail.length > 0 && (
        <ul className="space-y-0.5 pl-5 text-meta text-muted tabular-nums" data-testid="simple-inspect-detail">
          {detail.map((d, i) => <li key={i}>{d}</li>)}
        </ul>
      )}
    </div>
  );
}

type VerificationMeta = {
  cov: NonNullable<Answer["coverage"]>;
  rawUntraced: string[];
  working: string[];
  chk: Answer["check"];
  showUntracedLine: boolean;
  /** the answer against its own ledger of what was asked (server ``ask_ledger``): its one
   * line, and each fact found but not stated or form not kept */
  coverageLine: string | null;
  notStated: string[];
};

/** The answer's coverage of what was asked, as the server says it: the line (a warning when
 * something found is not stated) and every finding, each once. */
function CoverageLines({ line, notStated }: { line: string | null; notStated: string[] }) {
  if (!line && notStated.length === 0) return null;
  return (
    <div className="space-y-1 text-[15px]" data-testid="answer-coverage">
      {line && <p className={notStated.length > 0 ? "text-risk" : "text-muted"}>{line}</p>}
      {notStated.length > 0 && (
        <ul className="list-disc space-y-0.5 pl-5 text-fg" data-testid="answer-not-stated">
          {notStated.map((s, i) => <li key={i}>{s}</li>)}
        </ul>
      )}
    </div>
  );
}

/** The "Sources & verification" / "Needs review" panel under an answer: the check, the
 * steps, the figures' working, the queries (``sqlSources``: none when the same panel's
 * data tables already show each query), what was read and any figure not traced. One body
 * for both places the panel opens. */
function VerificationBody({ meta, inspect, steps, sqlSources, sources }: {
  meta: VerificationMeta;
  inspect: NonNullable<Answer["inspect"]> | null;
  steps: string[];
  sqlSources: Cited[];
  sources?: { ordered: Source[]; cited: Cited[]; stepOf: ReadonlyMap<number, number>; scope: string; leftOut?: Answer["sources_left_out"] };
}) {
  const shownSteps = steps.filter((st) => !meta.working.includes(st));
  const proofSql = new Set(groupWorking(meta.working).groups.map((g) => g.sql));
  // what was read that no step says: a part of the question not read, a search, or one that
  // read only some of what matched ("40 read; at least 54 match"); a part whose every view a
  // step reads is that step's, with its own count
  const stepViews = new Set((sources?.cited ?? []).filter((t) => !!t.query).flatMap((t) => (t.work?.views ?? []).map((v) => v.toLowerCase())));
  const readNotes = meta.cov
    .filter((p) => {
      const views = (p.sources ?? []).length > 0 ? p.sources ?? [] : [p.part.replace(/^read:\s*/i, "")];
      return !p.reads || p.more || !views.every((v) => stepViews.has(v.trim().toLowerCase()));
    })
    .map((p) => {
      const period = cleanCoveragePeriod(p.period);
      return `${p.reads ? "Also read" : "Not read:"} ${midName(partName(p))}${period ? ` (${period})` : ""}${p.reads ? `: ${partLine(p)}` : ""}.`;
    });
  const viewNames = (t: Cited) => {
    const views = (t.work?.views ?? []).length > 0 ? t.work!.views : (t.profile?.views ?? []);
    return listed([...new Set(views.map((v) => humanizeSourceName(v)).filter(Boolean))].map(midName));
  };
  const status = statusOf(meta.chk, inspect, checkLine);
  const showSql = sqlSources.some((src) => !proofSql.has((src.query ?? "").trim()));
  const howCount = shownSteps.length + readNotes.length;
  return (
    <>
      <StatusLine {...status} />
      <CoverageLines line={meta.coverageLine} notStated={meta.notStated} />
      {sources && (sources.ordered.length > 0 || !!sources.leftOut) && (
        <AnswerSources sources={sources.ordered} cited={sources.cited} stepOf={sources.stepOf} steps={steps} viewNames={viewNames} scope={sources.scope} leftOut={sources.leftOut} />
      )}
      {(howCount > 0 || meta.working.length > 0 || showSql) && (
        <details className="group border-t border-border pt-3" data-testid="how-calculated">
          <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 text-[14px] font-medium text-muted hover:text-fg [&::-webkit-details-marker]:hidden">
            <ChevronRight className="size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:rotate-90" strokeWidth={2} aria-hidden />
            <span>How it was read{shownSteps.length > 0 ? ` (${plural(shownSteps.length, "step")})` : ""}</span>
          </summary>
          <div className="mt-2 space-y-3 text-[15px] leading-[1.55] text-muted">
            {/* the steps in words; the statements themselves only under "Inspect SQL" */}
            <div className="space-y-3" data-testid="how-calculated-steps">
            {shownSteps.length > 0 && (
              <ol className="list-decimal space-y-1 pl-5">
                {shownSteps.map((step, i) => <li key={i}>{step}</li>)}
              </ol>
            )}
            {readNotes.length > 0 && (
              <ul className="space-y-1" data-testid="simple-coverage">
                {readNotes.map((n, i) => <li key={i}>{n}</li>)}
              </ul>
            )}
            {meta.working.length > 0 && (
              <div className="space-y-1.5">
                <p className="text-meta font-semibold text-fg">Figures checked against the rows read</p>
                <Proof lines={meta.working} testId="simple-working" />
              </div>
            )}
            </div>
            {showSql && (
              <details data-testid="how-calculated-sql">
                <summary className="cursor-pointer font-medium text-muted hover:text-fg">
                  Inspect SQL ({sqlSources.length})
                </summary>
                <div className="mt-1.5 space-y-2">
                  {sqlSources.map((s, i) => (
                    <div key={i} className="space-y-0.5">
                      <p className="text-meta text-muted">{humanizeSourceName(s.about)}</p>
                      <pre className="overflow-x-auto whitespace-pre-wrap rounded-lg bg-surface-2 p-3 font-mono text-[12px] leading-5">{s.query}</pre>
                    </div>
                  ))}
                </div>
              </details>
            )}
          </div>
        </details>
      )}
      {meta.showUntracedLine && (
        <p className="text-risk" data-testid="simple-untraced">
          Not traced to a record: {meta.rawUntraced.join(", ")}.
        </p>
      )}
    </>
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

const PROSE_CLASS = "ask-prose space-y-3.5 text-[16.5px] leading-[1.65] text-fg";

function renderRichOrOptions(
  text: string,
  key: string,
  onChooseOption?: (prompt: string) => void,
  knownRecords?: ReadonlySet<string>,
): ReactNode {
  const parsed = parseStructuredOptions(text);
  if (!parsed) {
    return (
      <RichText
        key={key}
        blocks={parseMarkdown(text)}
        rawText={text}
        linkRecords
        knownRecords={knownRecords}
        className={PROSE_CLASS}
      />
    );
  }
  return (
    <div key={key} className="min-w-0 space-y-3.5">
      {parsed.before && (
        <RichText
          blocks={parseMarkdown(parsed.before)}
          rawText={parsed.before}
          linkRecords
          knownRecords={knownRecords}
          className={PROSE_CLASS}
        />
      )}
      <StructuredOptionsCards parsed={parsed} onChooseOption={onChooseOption} />
      {parsed.after && (
        <RichText
          blocks={parseMarkdown(parsed.after)}
          rawText={parsed.after}
          linkRecords
          knownRecords={knownRecords}
          className={PROSE_CLASS}
        />
      )}
    </div>
  );
}

function renderProseWithInlineCharts(
  text: string,
  charts: AskChart[],
  placed: Set<number>,
  chartQuestion: string | undefined,
  keyPrefix: string,
  onOpenChartPanel?: () => void,
  chartPanelActive?: boolean,
  onChooseOption?: (prompt: string) => void,
  knownRecords?: ReadonlySet<string>,
): ReactNode[] {
  const parts: ReactNode[] = [];
  let last = 0;
  let match: RegExpExecArray | null;
  CHART_TOKEN.lastIndex = 0;
  while ((match = CHART_TOKEN.exec(text)) !== null) {
    const before = text.slice(last, match.index).trim();
    if (before) {
      parts.push(renderRichOrOptions(before, `${keyPrefix}-t-${last}`, onChooseOption, knownRecords));
    }
    const idx = Number(match[1]);
    if (Number.isInteger(idx) && idx >= 0 && idx < charts.length && !placed.has(idx)) {
      placed.add(idx);
      parts.push(
        <AnswerCharts
          key={`${keyPrefix}-c-${idx}`}
          charts={[charts[idx]]}
          question={chartQuestion}
          onOpenPanel={idx === 0 ? onOpenChartPanel : undefined}
          panelActive={chartPanelActive}
        />,
      );
    }
    last = match.index + match[0].length;
  }
  const after = text.slice(last).trim();
  if (after) {
    parts.push(renderRichOrOptions(after, `${keyPrefix}-t-${last}`, onChooseOption, knownRecords));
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

/** Where the answer's items blocks stood: the text split at each ``[[items]]`` line. */
export const ITEMS_MARK = /\n*^[ \t]*\[\[items\]\][ \t]*$\n*/m;
export function splitItemMarks(text: string): string[] {
  return text.split(new RegExp(ITEMS_MARK.source, "gm"));
}

export function AnswerText({
  text,
  muted = false,
  charts,
  chartQuestion,
  onOpenChartPanel,
  chartPanelActive = false,
  onChooseOption,
  knownRecords,
}: {
  text: string;
  muted?: boolean;
  charts?: AskChart[];
  chartQuestion?: string;
  onOpenChartPanel?: () => void;
  chartPanelActive?: boolean;
  onChooseOption?: (prompt: string) => void;
  knownRecords?: ReadonlySet<string>;
}) {
  const allCharts = charts ?? [];
  const segments = splitTables(text);

  if (allCharts.length === 0) {
    return (
      <div className={muted ? "min-w-0 max-w-full space-y-3 text-muted" : "min-w-0 max-w-full space-y-3"} data-testid="simple-answer-text">
        {segments.map((s, i) =>
          s.kind === "table" ? (
            <Table key={i} head={s.head} rows={s.rows} written knownRecords={knownRecords} />
          ) : (
            renderRichOrOptions(s.text, `seg-${i}`, onChooseOption, knownRecords)
          ),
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
  const chartBlock =
    remaining.length > 0 ? (
      <AnswerCharts
        key="answer-charts-top"
        charts={remaining}
        question={chartQuestion}
        onOpenPanel={onOpenChartPanel}
        panelActive={chartPanelActive}
      />
    ) : null;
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
      if (!sameAsChart(s.head, s.rows, allCharts)) nodes.push(<Table key={`seg-${i}`} head={s.head} rows={s.rows} written knownRecords={knownRecords} />);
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
      nodes.push(
        ...renderProseWithInlineCharts(
          s.text,
          allCharts,
          renderedInline,
          chartQuestion,
          `seg-${i}`,
          onOpenChartPanel,
          chartPanelActive,
          onChooseOption,
          knownRecords,
        ),
      );
      if (!inserted && chartBlock) {
        nodes.push(chartBlock);
        inserted = true;
      }
      return;
    }

    const blocks = parseMarkdown(s.text);
    if (!inserted && chartBlock) {
      if (blocks.length > 0 && blocks[0].kind === "p") {
        nodes.push(<RichText key={`seg-${i}-lead`} blocks={[blocks[0]]} linkRecords knownRecords={knownRecords} className={PROSE_CLASS} />);
        nodes.push(chartBlock);
        inserted = true;
        if (blocks.length > 1) {
          const chunks = s.text.split(/\n\s*\n/);
          const firstChunkBlocks = parseMarkdown(chunks[0] ?? "");
          const restRaw = chunks.slice(1).join("\n\n");
          if (firstChunkBlocks.length === 1 && restRaw.trim()) {
            nodes.push(renderRichOrOptions(restRaw, `seg-${i}-rest`, onChooseOption, knownRecords));
          } else if (firstChunkBlocks.length > 1 && restRaw.trim()) {
            nodes.push(
              <RichText
                key={`seg-${i}-rest-inline`}
                blocks={firstChunkBlocks.slice(1)}
                linkRecords
                knownRecords={knownRecords}
                className={PROSE_CLASS}
              />,
            );
            nodes.push(renderRichOrOptions(restRaw, `seg-${i}-rest`, onChooseOption, knownRecords));
          } else {
            nodes.push(
              <RichText
                key={`seg-${i}-rest`}
                blocks={blocks.slice(1)}
                linkRecords
                knownRecords={knownRecords}
                className={PROSE_CLASS}
              />,
            );
          }
        }
        return;
      }
      nodes.push(chartBlock);
      inserted = true;
    }
    nodes.push(renderRichOrOptions(s.text, `seg-${i}`, onChooseOption, knownRecords));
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

function ownedBy(owner: string | null | undefined): string {
  const o = (owner ?? "").trim();
  if (!o) return "the agreed";
  return o.endsWith("s") ? `${o}' agreed` : `${o}'s agreed`;
}

/** Plain-language steps ("How this was calculated"): one business sentence per agreed
 * definition used and per read ("Read supplier invoices where document date on or after
 * 1 Jan 2025 and supplier contains “stork” (92 rows)."), each once. Never a statement's
 * text, a table name or a quoted list of values: the SQL is behind "Inspect SQL". */
export function calculationSteps(answer: Answer): string[] {
  return stepsOf(answer).steps;
}

/** The steps, and for each cited result (by its position in ``answer.cited``) the number of
 * the step that read it: a source's chain of custody names that step. */
export function stepsOf(answer: Answer): { steps: string[]; stepOf: Map<number, number> } {
  const steps: string[] = [];
  const stepOf = new Map<number, number>();
  const seen = new Map<string, number>();
  let citedAt = -1;
  const add = (line: string) => {
    const clean = line.trim();
    if (!clean) return;
    if (!seen.has(clean)) {
      steps.push(clean);
      seen.set(clean, steps.length);
    }
    if (citedAt >= 0) stepOf.set(citedAt, seen.get(clean)!);
  };
  const viaMeasure = new Set<string>();
  for (const t of answer.cited ?? []) if (t.query && t.measure?.id) viaMeasure.add(t.measure.id);
  for (const d of answer.definitions ?? []) {
    if (!viaMeasure.has(d.id)) add(`Used ${ownedBy(d.owner)} definition of ${d.name}.`);
  }
  for (const [ci, t] of (answer.cited ?? []).entries()) {
    citedAt = ci;
    if (!t.query) continue;
    const views = (t.work?.views ?? []).length > 0 ? t.work!.views : (t.profile?.views ?? []);
    const names = [...new Set((views.length > 0 ? views : [t.about]).map((v) => humanizeSourceName(v)).filter(Boolean))];
    const label = names.length > 0 ? listed(names.map(midName)) : "the records";
    const said = t.work?.said ?? [];
    if (t.measure?.name) {
      // a measure is said by its name and owner; its own rules are the definition (behind the
      // measure line), only the period it was read for is said here
      const when = windowsOf(said);
      const owner = (t.measure.owner ?? "").trim();
      add(`${t.measure.name}${owner ? `, as ${owner} defines it` : ""}${when.length ? `, ${when.join(", ")}` : ""}${t.records > 0 ? ` (${plural(t.records, "row")})` : ""}.`);
      continue;
    }
    // what it totals by (``work.grouped``): its rows are groups, said as such
    const grouped = (t.work?.grouped ?? []).filter(Boolean);
    const by = grouped.length > 0 ? ` grouped by ${listed(grouped)}` : "";
    const found = t.records > 0 ? ` (${grouped.length > 0 ? plural(t.records, "group") : `${t.records.toLocaleString()} found`})` : "";
    const state = said.length === 1 ? /^status is (\w[\w -]*)$/i.exec(said[0]) : null;
    if (names.length > 2 && state) {
      // one state looked for across several kinds of records: "open items across ..."
      add(`Looked for ${state[1].toLowerCase()} items across ${label}${by}${found}.`);
      continue;
    }
    // conditions on different reads inside one statement (``work.parts``): each with its table
    const parts = (t.work?.parts ?? []).filter(Boolean);
    if (names.length > 2 && parts.length > 1) {
      add(`Looked across ${label}${by}: ${parts.join("; ")}${found}.`);
      continue;
    }
    if (names.length > 2) {
      add(`Looked across ${label}${by}${conditionsClause(said)}${found}.`);
      continue;
    }
    const count = t.records > 0 ? ` (${plural(t.records, grouped.length > 0 ? "group" : "row")})` : "";
    add(parts.length > 1 ? `Read ${label}${by}: ${parts.join("; ")}${count}.` : `Read ${label}${by}${conditionsClause(said)}${count}.`);
  }
  citedAt = -1;
  for (const w of answer.working ?? []) {
    if (/from the statement\b/i.test(w)) continue;
    if (/^not in any result read\s*:/i.test(w.trim())) continue;
    if (RAW_SQL_FRAGMENT_RE.test(w)) continue;
    add(w);
  }
  return { steps, stepOf };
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
  // a made document has its report page: one click from the card, not only from the panel
  const first = artifact.kind === "document" ? artifact.documents?.[0] : undefined;
  const report = first ? reportHref(first.download_url) : null;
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
        <p className="truncate whitespace-nowrap text-[15px] leading-5 font-semibold text-fg" title={artifact.title}>{artifact.title ? artifact.title[0].toUpperCase() + artifact.title.slice(1) : artifact.title}</p>
        <p className="truncate whitespace-nowrap text-[13px] leading-5 text-muted">{artifact.subtitle}</p>
      </div>
      {report ? (
        <a href={report} target="_blank" rel="noreferrer" className="btn shrink-0" data-testid="artifact-report-link">
          <span>Open report</span>
        </a>
      ) : null}
      <button
        type="button"
        onClick={() => onOpen(artifact)}
        data-testid="open-side-panel"
        aria-pressed={active}
        className="btn shrink-0"
      >
        <PanelRightOpen className="size-4 shrink-0" strokeWidth={2} aria-hidden />
        <span className="artifact-label-long">{active ? "Viewing in side panel" : "Open in side panel"}</span>
        {/* a narrow answer column keeps a word on the button, never an unlabelled icon */}
        <span className="artifact-label-short">{active ? "Viewing" : "Open"}</span>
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
  checking,
  progress,
  onAsk,
  onDeeper,
  onRetry,
  onOpenArtifact,
  activeArtifactId,
  noteRecord,
  showNote = false,
  displayFormat,
  turnSteps,
  priorEvidence,
  priorRecords,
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
  /** What the session is checking the answer shown against, while it checks it. */
  checking?: string;
  progress?: ReactNode;
  onAsk?: (q: string) => void;
  onDeeper?: () => void;
  onRetry?: () => void;
  onOpenArtifact?: (artifact: CanvasArtifact) => void;
  activeArtifactId?: string | null;
  noteRecord?: string;
  showNote?: boolean;
  displayFormat?: AskDisplayFormatId;
  turnSteps?: string[];
  priorEvidence?: NonNullable<Answer["evidence"]>;
  priorRecords?: ReadonlySet<string>;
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
  // the session's own check of the answer shown: live while it checks, then how it ended
  const selfCheck = checkedLine(answer?.checked, answer ? null : checking);
  const [activeView, setActiveView] = useState<AskDisplayFormatId>(displayFormat ?? "brief");
  useEffect(() => {
    setActiveView(displayFormat ?? "brief");
  }, [displayFormat]);
  const [moreOpen, setMoreOpen] = useState(false);
  const [morePlacement, setMorePlacement] = useState<"up" | "down">("up");
  const [noteOpen, setNoteOpen] = useState(false);
  const [noteSavedKind, setNoteSavedKind] = useState<"fact" | "instruction" | null>(null);
  const [sqlOpen, setSqlOpen] = useState(false);
  const [emailBusy, setEmailBusy] = useState(false);
  const [emailDraft, setEmailDraft] = useState<EmailDraftPrepared | null>(null);
  const [emailNote, setEmailNote] = useState<string | null>(null);
  const [emailError, setEmailError] = useState<string | null>(null);
  const [copiedCsvMenu, setCopiedCsvMenu] = useState(false);
  const moreRef = useRef<HTMLDivElement>(null);
  const moreButtonRef = useRef<HTMLButtonElement>(null);
  const copyCsvCloseTimerRef = useRef<number | null>(null);
  const copyCsvResetTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (copyCsvCloseTimerRef.current !== null) window.clearTimeout(copyCsvCloseTimerRef.current);
      if (copyCsvResetTimerRef.current !== null) window.clearTimeout(copyCsvResetTimerRef.current);
    };
  }, []);

  const toggleMore = () => {
    if (!moreOpen) {
      const rect = moreButtonRef.current?.getBoundingClientRect();
      setMorePlacement(rect && rect.top < 360 ? "down" : "up");
      setMoreOpen(true);
    } else {
      setMoreOpen(false);
    }
  };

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
  const knownRecords = useMemo(
    () => knownAnswerRecords(answer, priorEvidence, priorRecords),
    [answer, priorEvidence, priorRecords],
  );
  const dedupedEvidence = useMemo(
    () => deduplicateEvidence(answer?.evidence ?? []),
    [answer?.evidence],
  );
  const evidenceGroups = useMemo(
    () => summarizeEvidenceGroups(dedupedEvidence),
    [dedupedEvidence],
  );
  const n = sourceCount(cited);
  const nonSearchCited = dedupedEvidence.length > 0
    ? cited.filter((t) => !!t.query || t.about !== "mail, Teams and documents")
    : cited;
  const sourcesSummaryCount = dedupedEvidence.length > 0 ? dedupedEvidence.length : n;
  const sourcesSummaryNoun = dedupedEvidence.length > 0 ? "source" : "record";
  // Inline charts in Brief come strictly from intentional server-provided charts (never auto-synthesized from intermediate lookup tables).
  const activeCharts = (answer?.charts && answer.charts.length > 0 ? answer.charts : charts) ?? [];
  const chartQuestion = answer?.question ?? question;
  const pinnableChart = activeCharts.find((c) => !!c.sql);
  const followUps = (answer?.follow_ups ?? []).filter((q) => typeof q === "string" && q.trim().length > 0);
  const stepRead = answer ? stepsOf(answer) : { steps: [] as string[], stepOf: new Map<number, number>() };
  const steps = stepRead.steps;
  const sqlSources = cited.filter((t) => !!t.query);
  const answerQuestion = (answer?.question || question || "").trim();
  const artifacts = (!busy || activeCharts.length > 0) && !answer?.clarify && !answer?.assistant_unavailable
    ? artifactsFromAnswer(answer, activeCharts, answerQuestion, turnId ?? answer?.answer_id ?? "turn")
    : [];
  const chartArtifact = artifacts.find((a) => a.kind === "chart") ?? null;
  // Never double-render an inline chart or table as a duplicate bottom card; keep stream cards for generated documents only.
  const streamArtifacts = artifacts.filter((a) => a.kind === "document");
  const openChartPanel = onOpenArtifact && chartArtifact ? () => onOpenArtifact(chartArtifact) : undefined;
  const chartPanelActive = Boolean(chartArtifact && activeArtifactId === chartArtifact.id);
  const hasMdTable = useMemo(
    () =>
      !busy &&
      !!answer?.direct_answer &&
      splitTables(answer.direct_answer).some(
        (b) => b.kind === "table" && b.head.length > 0 && b.rows.length > 0,
      ),
    [busy, answer?.direct_answer],
  );
  const hasStructuredOptions = useMemo(
    () => Boolean(!busy && answer?.direct_answer && parseStructuredOptions(answer.direct_answer)),
    [busy, answer?.direct_answer],
  );
  const primaryTable = useMemo(() => {
    if (busy || !answer || answer.clarify || answer.assistant_unavailable) return null;
    return extractAllTables(answer, answerQuestion || undefined, undefined, undefined)[0] ?? null;
  }, [answer, answerQuestion, busy]);

  const handleCopyMenuCsv = async () => {
    if (!primaryTable) return;
    const csv = toCsv(primaryTable.columns, primaryTable.rows);
    try {
      await navigator.clipboard?.writeText(csv);
      setCopiedCsvMenu(true);
      if (copyCsvCloseTimerRef.current !== null) window.clearTimeout(copyCsvCloseTimerRef.current);
      if (copyCsvResetTimerRef.current !== null) window.clearTimeout(copyCsvResetTimerRef.current);
      copyCsvCloseTimerRef.current = window.setTimeout(() => {
        setMoreOpen(false);
        copyCsvCloseTimerRef.current = null;
      }, 600);
      copyCsvResetTimerRef.current = window.setTimeout(() => {
        setCopiedCsvMenu(false);
        copyCsvResetTimerRef.current = null;
      }, 1800);
    } catch {
      setMoreOpen(false);
    }
  };

  const handleDownloadMenuCsv = () => {
    if (!primaryTable) return;
    const csv = toCsv(primaryTable.columns, primaryTable.rows);
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const link = document.createElement("a");
    link.href = url;
    link.download = fileName(primaryTable.title || answerQuestion || "table", "csv");
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
    setMoreOpen(false);
  };

  const hasStructured =
    !busy &&
    !!answer &&
    !answer.clarify &&
    !answer.assistant_unavailable &&
    (cited.some((c) => c.columns.length > 0 && c.rows.length > 0) ||
      dedupedEvidence.length > 0 ||
      activeCharts.length > 0 ||
      (answer.subjects?.length ?? 0) > 0 ||
      (answer.facts?.length ?? 0) > 0 ||
      (answer.work_items?.length ?? 0) > 0 ||
      (answer.state_cards?.length ?? 0) > 0 ||
      sqlSources.length > 0 ||
      hasMdTable ||
      (priorEvidence?.length ?? 0) > 0);
  const inspectData = answer?.inspect && answer.inspect.status !== "not_checked" ? answer.inspect : null;
  const cleanInspect = useMemo(() => {
    if (!inspectData) return null;
    const cleanedPlain = (inspectData.plain || "")
      .replace(/\s*\(see each under the answer\)/gi, "")
      .replace(/\s{2,}/g, " ")
      .trim();
    return { ...inspectData, plain: cleanedPlain || inspectData.plain };
  }, [inspectData]);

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

  const [provenanceOpen, setProvenanceOpen] = useState(false);
  // the sources numbered as the list shows them; the answer's text carries their numbers
  const orderedSources = useMemo(() => orderSources(dedupedEvidence), [dedupedEvidence]);
  const sourceGroups = useMemo(() => summarizeEvidenceGroups(orderedSources), [orderedSources]);
  const citeScope = answer?.answer_id ?? "";
  const markedText = useMemo(() => (text && !busy ? citationMarks(text, orderedSources) : text), [text, busy, orderedSources]);
  // the answer's items blocks print where each stood in its text (``[[items]]``); a group with
  // no place (an answer kept before) prints under the answer
  const textParts = useMemo(() => splitItemMarks(markedText ?? ""), [markedText]);
  const placedItems = (at: number) => (answer?.work_items ?? []).filter((g) => g.at === at);
  const unplacedItems = (answer?.work_items ?? []).filter((g) => typeof g.at !== "number" || g.at >= textParts.length - 1);
  useEffect(() => {
    // a number in the answer was clicked: open this answer's sources
    const on = (e: Event) => {
      const d = (e as CustomEvent<{ scope: string }>).detail;
      if (d && citeScope && d.scope === citeScope) setProvenanceOpen(true);
    };
    window.addEventListener("workbench:show-source", on);
    return () => window.removeEventListener("workbench:show-source", on);
  }, [citeScope]);

  const canExport = !!answer && !answer.clarify && Boolean(answer.direct_answer || cited.length > 0 || (answer.charts ?? []).length > 0);

  const hasVerificationDetails = Boolean(
    answer &&
      ((answer.coverage ?? []).length > 0 ||
        (answer.untraced ?? []).length > 0 ||
        (answer.working ?? []).length > 0 ||
        steps.length > 0 ||
        !!answer.check ||
        !!answer.sources_left_out ||
        !!answer.inspect?.coverage ||
        !!cleanInspect),
  );
  const hasSourcesDisclosure = Boolean(
    answer &&
      (dedupedEvidence.length === 0
        ? cited.length > 0
        : nonSearchCited.length > 0 || (answer.coverage ?? []).length > 0 || (answer.cited_more ?? 0) > 0),
  );

  // Deduplicated verification state: never flash amber "Needs review" for benign arithmetic sums/counts
  // and never repeat the same untraced figure notice 3 times inside the drawer.
  const verificationMeta = useMemo(() => {
    if (!answer) return null;
    const cov = answer.coverage ?? [];
    const rawUntraced = answer.untraced ?? [];
    // the check sorts the untraced figures against the rows read (``inspect.not_found``):
    // only those no read holds count; a turn kept before that has only the raw list
    const sorted = Array.isArray(cleanInspect?.not_found);
    const significantUntraced = (sorted ? cleanInspect?.not_found ?? [] : rawUntraced).filter((u) => !isBenignUntracedEntry(u));
    const chk = answer.check;
    // Filter out duplicate "not in any result read: ..." lines from Proof working so it never prints 3x
    const working = (answer.working ?? []).filter((w) => !/^not in any result read\s*:/i.test(w.trim()));
    const inspectMentionsUntraced = sorted || Boolean(
      cleanInspect?.plain && /\b(?:not tied|not traced|untraced|not in any)\b/i.test(cleanInspect.plain),
    );
    const hasConflict =
      chk?.status === "flagged" ||
      chk?.status === "disagrees" ||
      cleanInspect?.status === "disagrees";
    const checkPassed =
      chk?.status === "checked" || chk?.status === "repaired" || cleanInspect?.status === "agrees";
    // read from the answer's own inspect (shown whatever its figure status): a fact found
    // but not stated always needs review
    const notStated = answer.inspect?.not_stated ?? [];
    const coverageLine = answer.inspect?.coverage || null;
    const flagged = hasConflict || notStated.length > 0 || (!checkPassed && significantUntraced.length > 0);
    const showUntracedLine =
      rawUntraced.length > 0 && !inspectMentionsUntraced && (flagged || significantUntraced.length > 0);
    const foundCount =
      dedupedEvidence.length > 0
        ? dedupedEvidence.length
        : n > 0
          ? n
          : cov.reduce((acc, p) => acc + (p.found ?? 0), 0);
    const label = flagged
      ? "Needs review"
      : checkPassed
        ? "Verified"
        : steps.length > 0
          ? "How this was calculated"
          : "Read summary";
    return {
      cov,
      rawUntraced,
      working,
      chk,
      flagged,
      showUntracedLine,
      foundCount,
      label,
      coverageLine,
      notStated,
    };
  }, [answer, cleanInspect, dedupedEvidence.length, n, steps.length]);

  const briefBody = answer?.assistant_unavailable ? (
    <ErrorNotice
      message={(answer.direct_answer || "The assistant could not finish this answer.").trim()}
      tone="notice"
      onRetry={onRetry}
    />
  ) : (
    <>
      {text ? (
        <CiteScope.Provider value={citeScope}>
        {textParts.map((part, k) => (
          <Fragment key={k}>
            {k > 0 ? <WorkItems groups={placedItems(k - 1)} /> : null}
            {part.trim() ? (
              <AnswerText
                text={part}
                charts={k === 0 ? activeCharts : []}
                chartQuestion={chartQuestion}
                onOpenChartPanel={openChartPanel}
                chartPanelActive={chartPanelActive}
                onChooseOption={onAsk}
                knownRecords={knownRecords}
              />
            ) : null}
          </Fragment>
        ))}
        </CiteScope.Provider>
      ) : (
        <>
          {activeCharts.length > 0 && (
            <AnswerCharts
              charts={activeCharts}
              question={chartQuestion}
              onOpenPanel={openChartPanel}
              panelActive={chartPanelActive}
            />
          )}
          {busy && !progress && <p className="text-[13px] text-muted">{status ?? "Working on it"}</p>}
        </>
      )}
      {onOpenArtifact && streamArtifacts.length > 0 && (
        <div className="space-y-2" data-testid="artifact-cards">
          {streamArtifacts.map((art) => (
            <ArtifactStreamCard
              key={art.id}
              artifact={art}
              active={activeArtifactId === art.id}
              onOpen={onOpenArtifact}
            />
          ))}
        </div>
      )}
      {answer && hasExtras(answer.extras) && (
        <CiteScope.Provider value={citeScope}>
          <AnswerExtras extras={answer.extras} mark={(t) => citationMarks(t, orderedSources)} />
        </CiteScope.Provider>
      )}
      {answer && unplacedItems.length > 0 && <WorkItems groups={unplacedItems} />}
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
      {cleanInspect && cleanInspect.status === "disagrees" && <InspectLine inspect={cleanInspect} />}
      {answer && dedupedEvidence.length > 0 && (
        <section
          className="space-y-2 border-t border-border/50 pt-2.5 text-[12.5px]"
          aria-label="Chain of custody"
          data-testid="chain-of-custody"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-0.5 text-muted">
              {verificationMeta?.flagged && (
                <ShieldAlert className="size-3.5 shrink-0 text-risk" strokeWidth={2} aria-hidden />
              )}
              {/* the sources as the list counts them (one per thread, one per set of like records), every system named */}
              <span className="font-medium text-fg tabular-nums">{plural(orderedSources.length, "source")}</span>
              {sourceGroups.length > 0 && (
                <span className="text-muted tabular-nums">
                  · {sourceGroups.map((g) => `${g.label} ${g.count}`).join(", ")}
                </span>
              )}
              {/* a thread's messages and like records are one source each: the records behind them said too */}
              {dedupedEvidence.length > orderedSources.length && (
                <span className="text-muted tabular-nums">· {dedupedEvidence.length.toLocaleString("en-US")} records and messages read</span>
              )}
            </div>
            {/* -mx-2: the buttons' own padding never moves their words off the column's edges */}
            <div className="-mx-2 flex shrink-0 items-center gap-1.5">
              {(hasVerificationDetails || hasSourcesDisclosure) && (
                <button
                  type="button"
                  onClick={() => setProvenanceOpen((v) => !v)}
                  aria-expanded={provenanceOpen}
                  data-testid="provenance-toggle"
                  className="inline-flex h-6 items-center gap-1 rounded-md px-2 text-[12px] font-medium text-muted transition-colors hover:bg-surface-2 hover:text-fg cursor-pointer"
                >
                  <span>{verificationMeta?.flagged ? "Needs review" : "Sources & verification"}</span>
                  <ChevronRight
                    className={cn("size-3.5 shrink-0 text-faint transition-transform duration-150", provenanceOpen && "rotate-90")}
                    strokeWidth={2}
                    aria-hidden
                  />
                </button>
              )}
              {hasStructured && (
                <button
                  type="button"
                  onClick={() => setActiveView("evidence")}
                  data-testid="chain-of-custody-view-all"
                  className="inline-flex shrink-0 items-center gap-1 rounded-md px-2 py-0.5 text-[12px] font-medium text-accent transition-colors hover:bg-accent-soft/60 cursor-pointer"
                >
                  <span>View all</span>
                  <ArrowRight className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                </button>
              )}
            </div>
          </div>
          {provenanceOpen && verificationMeta && (
            <div
              className="w-full space-y-4 rounded-[10px] border border-border bg-raised px-6 py-5 text-[15px] text-fg [&_:is(p,ol,ul)]:!max-w-none"
              data-testid="simple-verification"
            >
              {/* the panel's data tables show each query: no second list of the same SQL */}
              <VerificationBody
                meta={verificationMeta}
                inspect={cleanInspect}
                steps={steps}
                sqlSources={hasSourcesDisclosure && nonSearchCited.length > 0 ? [] : sqlSources}
                sources={{ ordered: orderedSources, cited: answer.cited ?? [], stepOf: stepRead.stepOf, scope: citeScope, leftOut: answer.sources_left_out }}
              />
              {hasSourcesDisclosure && nonSearchCited.length > 0 && (
                <details className="group" data-testid="simple-sources">
                  <summary className="inline-flex cursor-pointer list-none items-center gap-1.5 font-medium text-muted hover:text-fg [&::-webkit-details-marker]:hidden">
                    <ChevronRight className="size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:rotate-90" strokeWidth={2} aria-hidden />
                    <span>Data tables &amp; SQL ({plural(nonSearchCited.length, "table")})</span>
                  </summary>
                  <div className="space-y-3 pt-2.5">
                    {nonSearchCited.map((t, i) => (
                      <CitedSource key={i} t={t} />
                    ))}
                    {(answer.cited_more ?? 0) > 0 && (
                      <p className="text-[12px] text-muted" data-testid="simple-sources-more">
                        {plural(answer.cited_more ?? 0, "more result")} read, not listed here.
                      </p>
                    )}
                  </div>
                </details>
              )}
            </div>
          )}
        </section>
      )}
      {answer && dedupedEvidence.length === 0 && (hasVerificationDetails || hasSourcesDisclosure) && (
        <div className="flex flex-wrap items-start gap-x-2 gap-y-1.5 pt-0.5" data-testid="simple-provenance">
          {hasVerificationDetails && verificationMeta && (() => {
            const parts = [
              verificationMeta.label,
              verificationMeta.foundCount > 0 ? plural(verificationMeta.foundCount, "source") : null,
            ].filter(Boolean);
            return (
              <details className="group rounded-xl border border-transparent transition-all duration-150 open:w-full open:border-border open:bg-surface/55" data-testid="simple-verification">
                <summary className="inline-flex h-7 cursor-pointer list-none items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg group-open:w-full group-open:rounded-xl group-open:border-transparent group-open:px-3 group-open:py-2 group-open:hover:bg-hover/60 [&::-webkit-details-marker]:hidden">
                  {verificationMeta.flagged ? (
                    <ShieldAlert className="size-3.5 shrink-0 text-risk" strokeWidth={2} aria-hidden />
                  ) : (
                    <ShieldCheck className="size-3.5 shrink-0 text-ok" strokeWidth={2} aria-hidden />
                  )}
                  <span className="tabular-nums">{parts.join(" · ")}</span>
                  <ChevronRight className="ml-0.5 size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:ml-auto group-open:rotate-90" strokeWidth={2} aria-hidden />
                </summary>
                <div className="space-y-3.5 border-t border-border/60 px-4 py-3.5 text-[13px] leading-5">
                  <VerificationBody meta={verificationMeta} inspect={cleanInspect} steps={steps} sqlSources={sqlSources}
                    sources={{ ordered: [], cited: answer.cited ?? [], stepOf: stepRead.stepOf, scope: citeScope, leftOut: answer.sources_left_out }} />
                </div>
              </details>
            );
          })()}
          {hasSourcesDisclosure && (
            <details className="group open:w-full" data-testid="simple-sources">
              <summary className="inline-flex h-7 cursor-pointer list-none items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg [&::-webkit-details-marker]:hidden">
                <ChevronRight className="size-3.5 shrink-0 text-faint transition-transform duration-150 group-open:rotate-90" strokeWidth={2} aria-hidden />
                <span>{`Sources (${plural(sourcesSummaryCount, sourcesSummaryNoun)})`}</span>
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
      {answer && (answer.documents ?? []).length > 0 && (() => {
        const answerDocs = answer.documents ?? [];
        const singleDocInCard = Boolean(onOpenArtifact && streamArtifacts.length > 0 && answerDocs.length === 1);
        if (singleDocInCard) {
          const singleChanges = answerDocs[0]?.changes ?? [];
          if (singleChanges.length === 0) return null;
          return (
            <div className="mt-1 border-l border-border pl-3 text-[13px]" data-testid="document-changes">
              <p className="text-muted">
                {singleChanges.length === 1 ? "1 change" : `${singleChanges.length} changes`} from the original
              </p>
              <ol className="space-y-1">
                {singleChanges.map((c, i) => (
                  <li key={i}>
                    <span className="text-muted">{c.field}: </span>
                    {c.before && <del className="text-late">{c.before}</del>}
                    {c.before && c.after && " "}
                    {c.after && <ins className="text-ok no-underline">{c.after}</ins>}
                  </li>
                ))}
              </ol>
            </div>
          );
        }
        return (
          <ul className="space-y-1 text-[13px]" data-testid="simple-documents">
            {answerDocs.map((d) => {
              const safeDocHref = safeHref(d.download_url);
              return (
                <li key={d.download_url}>
                  <div className="flex flex-wrap items-center gap-2">
                    {safeDocHref ? (
                      <a className="font-medium text-fg underline decoration-border-strong underline-offset-4 transition-colors hover:decoration-fg" href={safeDocHref} download={d.name}>
                        {d.name}
                      </a>
                    ) : (
                      <span className="font-medium text-fg">{d.name}</span>
                    )}
                    <span className="text-muted">{Math.max(1, Math.round(d.size / 1024))} KB</span>
                    {reportHref(d.download_url) && (
                      <a className="text-muted underline decoration-border-strong underline-offset-4 hover:text-fg" href={reportHref(d.download_url) ?? undefined} target="_blank" rel="noreferrer" data-testid="document-report-link">
                        Open as report
                      </a>
                    )}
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
              );
            })}
          </ul>
        );
      })()}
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
    <article className="min-w-0 max-w-full space-y-4 [overflow-wrap:anywhere]" aria-busy={busy} data-testid="simple-answer">
      {progress}
      {hasStructured && answer ? (
        <AskDisplaySwitcher
          answer={answer}
          title={answerQuestion || undefined}
          view={activeView}
          onViewChange={setActiveView}
          briefContent={briefBody}
          hideBriefExportActions
          turnSteps={turnSteps}
          priorEvidence={priorEvidence}
        />
      ) : (
        briefBody
      )}
      {selfCheck ? (
        <div className="text-[12.5px] leading-5 text-muted" data-testid="answer-checked" data-state={answer?.checked?.state ?? "checking"}>
          <p>{selfCheck}</p>
          {answer?.checked?.state === "corrected" && answer.checked.before ? (
            <details className="mt-1">
              <summary className="cursor-pointer hover:text-fg">The answer shown first</summary>
              <p className="mt-1 whitespace-pre-wrap">{answer.checked.before}</p>
            </details>
          ) : null}
        </div>
      ) : null}
      {answer && !answer.assistant_unavailable && (
        <footer className="ask-footer-bar flex flex-wrap items-center gap-1 border-t border-border/60 pt-2.5" data-testid="simple-answer-footer">
          {!answer.clarify && (
            <CopyMarkdownButton
              answer={answer}
              question={answerQuestion}
              label="Copy"
              copiedLabel="Copied"
              className={UTIL_BTN}
            />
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
              <span>{emailBusy ? "Drafting" : "Draft email"}</span>
            </button>
          )}
          {!answer.clarify && (
            <SaveAnswerButton question={answerQuestion} conversationId={answer.conversation_id} />
          )}
          {!answer.clarify && (
            <ShareAnswerButton
              conversationId={answer.conversation_id}
              answer={answer}
              question={answerQuestion}
              className={UTIL_BTN}
            />
          )}
          {!answer.clarify && (
            <div ref={moreRef} className="relative inline-flex items-center">
              <button
                ref={moreButtonRef}
                type="button"
                onClick={toggleMore}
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
                  data-placement={morePlacement}
                  className={cn(
                    "absolute left-0 z-50 flex max-h-[min(340px,calc(100vh-120px))] w-56 flex-col gap-0.5 overflow-y-auto rounded-xl border border-border bg-raised p-1 shadow-pop",
                    morePlacement === "down" ? "top-full mt-1.5" : "bottom-full mb-1.5",
                  )}
                >
                  <CopyMarkdownButton
                    answer={answer}
                    question={answerQuestion}
                    label="Copy Markdown"
                    copiedLabel="Copied Markdown"
                    testId="answer-copy-md-menu"
                    className={MENU_ITEM_BTN}
                  />
                  {primaryTable && (
                    <>
                      <button
                        type="button"
                        onClick={() => void handleCopyMenuCsv()}
                        data-testid="answer-copy-csv-menu"
                        className={MENU_ITEM_BTN}
                      >
                        {copiedCsvMenu ? (
                          <Check className="size-3.5 shrink-0 text-ok" strokeWidth={2.2} aria-hidden />
                        ) : (
                          <Copy className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                        )}
                        <span>{copiedCsvMenu ? "Copied CSV" : "Copy CSV"}</span>
                      </button>
                      <button
                        type="button"
                        onClick={handleDownloadMenuCsv}
                        data-testid="answer-download-csv-menu"
                        className={MENU_ITEM_BTN}
                      >
                        <Download className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                        <span>Download CSV</span>
                      </button>
                    </>
                  )}
                  {canExport && (
                    <ExcelExportButton
                      title={answer.question || "Workbench answer"}
                      label="Export to Excel"
                      className={MENU_ITEM_BTN}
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
                  {onAsk && answerQuestion && (
                    <button
                      type="button"
                      onClick={() => {
                        setMoreOpen(false);
                        onAsk("Make a Word document (.docx) from your last answer, with its figures, tables and sources.");
                      }}
                      data-testid="make-document-btn"
                      className={MENU_ITEM_BTN}
                    >
                      <FileText className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                      <span>Make a document</span>
                    </button>
                  )}
                  {answerQuestion && (
                    <AskSchedulePopover question={answerQuestion} spaceLabel={spaceLabel} className="w-full" />
                  )}
                  <SaveAsInsightsPageButton answer={answer} charts={activeCharts} question={answerQuestion} className={MENU_ITEM_BTN} />
                  {pinnableChart && (
                    <PinToInsightsButton chart={pinnableChart} question={answerQuestion || "Pinned chart"} className={MENU_ITEM_BTN} />
                  )}
                  <PortToChartsButton answer={answer} chart={pinnableChart} question={answerQuestion} className={MENU_ITEM_BTN} />
                  <PinAnswerToHome answer={answer} chart={pinnableChart} className={MENU_ITEM_BTN} />
                  <PortToSwitchButton answer={answer} question={answerQuestion} className={MENU_ITEM_BTN} />
                  {answerQuestion && (
                    <HandAnswerToAssist question={answerQuestion} summary={answer.direct_answer || ""} className={MENU_ITEM_BTN} />
                  )}
                  <ReadAloudButton answer={answer} question={answerQuestion} className={MENU_ITEM_BTN} />
                  {onAsk && !hasStructuredOptions && (
                    <button
                      type="button"
                      onClick={() => {
                        setMoreOpen(false);
                        onAsk("Break down the decision options (Option A, Option B, Option C, Option D) with pros, risks, your recommended option, and why.");
                      }}
                      data-testid="answer-weigh-options"
                      className={MENU_ITEM_BTN}
                    >
                      <ListChecks className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                      <span>Weigh options (A–D)</span>
                    </button>
                  )}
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
