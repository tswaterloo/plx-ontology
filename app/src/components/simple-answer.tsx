"use client";

import { ShareAnswerItems } from "@/components/shared/share-from-answer";
import { BarChart3, Bookmark, Brain, Check, Copy, CornerDownRight, Download, Ellipsis, FileText, ListChecks, Mail, Pin, RotateCw, ShieldAlert, ShieldCheck, StickyNote, Workflow } from "@/lib/icons";
import { pinToHome } from "@/lib/home-pins";
import { tableToMarkdown } from "@/lib/ask-port";
import { CopyMarkdownButton, PortToChartsButton, PortToSwitchButton, ReadAloudButton, ShareAnswerButton } from "./ask-answer-actions";
import { extractAllTables } from "./ask-display-switcher";
import { TableScrollCue } from "./table-scroll-cue";
import { answerMarks, citationMarks, clickedSources, orderSources, type FigureLinks } from "./answer-sources";
import { useAskWorkspace } from "@/lib/ask-workspace";
import { useDesktopShell } from "./use-desktop-shell";
import { AnswerContextPanel, MadeCards, viewKey, viewTitle, type AnswerContext, type ContextView } from "./answer-context";
import { CiteScope, splitCites, CiteMarks, type FigureClick } from "@/lib/citations";
import { parseStructuredOptions, StructuredOptionsCards } from "./answer-parts";
import { amountColumns, groupAmountCell, colLabel, formatCellValue, isIdColumn, isMonthStartColumn, isRecordNumber, RecordCell } from "@/components/answer-format";
import Link from "next/link";
import dynamic from "next/dynamic";
import { Fragment, useCallback, useEffect, useId, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import { plural} from "@/lib/format";
import { useReveal } from "@/lib/reveal";
import { parseMarkdown } from "@/lib/markdown";
import { SIDEBAR_PINS_MAX, useSidebarPins } from "@/lib/sidebar-pins";
import { readerKeyFromAuth } from "@/components/ui/sidebar-pin-button";
import { useW } from "@/app/(w)/shell";
import type { ActionResult, Answer, CardActionOffer, EmailDraftPrepared} from "@/lib/types";
import { ASSIST_JOB_CONFIRM, prepareEmailDraft, requestAssistJob, saveInsight, saveInsightAnswer, saveMemory, type InsightAnswerSaveItem} from "@/lib/api";
import { plainError } from "@/lib/errors";
import { chartToTable, fileName, saveCsv, toCsv } from "@/components/charts/export";
import { ActionDialog } from "./card-actions";
import { ExcelExportButton } from "./excel-export-button";
import { conditionsClause, listed, windowsOf } from "@/lib/plain-working";
import { AnswerCharts, formatChartTableNumber, pinChartSpec, type AskChart, withoutChartBlocks } from "./answer-chart";
import { AttachmentNotes } from "./ask-drafts";
import { AskSchedulePopover } from "./ask-schedule-popover";
import { WorkItems } from "./work-items";
import { AnswerExtras, hasExtras } from "./answer-extras";
import { Feedback } from "./feedback";
import { PreparedChanges } from "./prepared-change";
import { ProposalCards } from "./proposal-cards";
import { ErrorNotice } from "./ui/notice";
import { Sheet } from "./ui/sheet";
import { useViewingAs } from "./view-as";
import { useAuth } from "@/components/auth";
import { wordFileId } from "./living-doc/origin";

// the living document (TipTap) loads only when an answer has one open
const LivingDoc = dynamic(() => import("./living-doc/living-doc").then((m) => m.LivingDoc), { ssr: false });
import { isOpsReader } from "@/components/shell-access";
import { cn } from "@/lib/cn";
import { inlines, splitTables, type Segment } from "@/lib/markdown";
export { splitTables, type Segment };
import { Inlines, RichText, checked, normalizeCurrencyTrailingZeros } from "./rich-text";
import { recordIndexKeys } from "@/lib/record-match";
import { artifactsFromAnswer, fileArtifact, filterHiddenTableColumns, knownAnswerRecords, type CanvasArtifact, type Cited } from "./ask-answer-helpers";
export { artifactsFromAnswer, knownAnswerRecords, type CanvasArtifact, type Cited };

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

const RAW_SQL_FRAGMENT_RE =
  /\b(?:ILIKE|LIKE|SIMILAR\s+TO|COALESCE|TO_JSONB|DATE_TRUNC|AT\s+TIME\s+ZONE|IS\s+NOT\s+TRUE|IS\s+TRUE|IS\s+NOT\s+NULL|IS\s+NULL|SELECT|FROM|WHERE|CAST)\b|ARRAY\s*\[|ANY\s*\(|::[a-z_]+|->>|->|<>|'%[^']*%'|\b[a-z]{1,4}\.[a-z_]+\b|\(\s*pilot\s*\)|\bis_test\b/i;


/** Coverage rows and missing/uncaptured coverage summary shown inside the expandable Sources panel (GG2). */
/** One missing piece as the model wrote it (its ```gap block, ``ask_blocks``): its own short
 * phrase for what is missing, then its own phrase for where it would be kept or who can fill
 * it in; no fixed sentence around them (owner 12-09). Only the first letter is raised and a
 * closing stop added. The list carries one "Not on record" label (``GapList``). */
export function gapLine(g: { what: string; where_it_would_live?: string | null }): string {
  const what = g.what.trim();
  const where = (g.where_it_would_live ?? "").trim().replace(/[.;:,\s]+$/, "");
  const head = what ? `${what[0].toUpperCase()}${what.slice(1)}`.replace(/[.;:,\s]+$/, "") : "";
  return where ? `${head}: ${where}.` : `${head}.`;
}

/** What the records lack, as the model said it, under one "Not on record" label. */
function GapList({ items, className, testId }: { items: NonNullable<Answer["not_found"]>; className?: string; testId: string }) {
  return (
    <div className={className} data-testid={testId}>
      <p>Not on record</p>
      <ul className="space-y-0.5">
        {items.map((g, i) => <li key={i}>{gapLine(g)}</li>)}
      </ul>
    </div>
  );
}

/** Strip internal "(no window recorded by the read)" filler from coverage period labels. */
export function cleanCoveragePeriod(period?: string | null): string | null {
  if (!period) return null;
  const cleaned = period
    .replace(/\(\s*no window recorded by the read\s*\)/gi, "")
    .replace(/\bno window recorded by the read\b/gi, "")
    .replace(/^[\s;,:\u2013\u2014-]+|[\s;,:\u2013\u2014-]+$/g, "")
    .replace(/\s*;\s*;\s*/g, "; ")
    .replace(/\s{2,}/g, " ")
    .trim();
  return cleaned || null;
}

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

/** A coverage part as people name it: its business views in words ("Sales invoice lines",
 * "Customer balances"), never a table name or the "Read:" prefix. */
export function partName(p: { part: string; sources?: readonly string[] | null }): string {
  const views = (p.sources ?? []).filter(Boolean);
  if (views.length === 0) return humanizeSourceName(p.part);
  const names = [...new Set(views.map((v) => humanizeSourceName(v)).filter(Boolean))];
  return listed(names.map((n, i) => (i === 0 ? n : midName(n))));
}

/** What was read that no step says: a part of the question not read, a search, or one that
 * read only some of what matched ("40 read; at least 54 match"); a part whose every view a
 * step reads is that step's, with its own count. Never left out silently. */
export function readNotes(answer: Answer): string[] {
  const stepViews = new Set((answer.cited ?? []).filter((t) => !!t.query || !!t.work).flatMap((t) => (t.work?.views ?? []).map((v) => v.toLowerCase())));
  return (answer.coverage ?? [])
    .filter((p) => {
      const views = (p.sources ?? []).length > 0 ? p.sources ?? [] : [p.part.replace(/^read:\s*/i, "")];
      return !p.reads || p.more || !views.every((v) => stepViews.has(v.trim().toLowerCase()));
    })
    .map((p) => {
      const period = cleanCoveragePeriod(p.period);
      return `${p.reads ? "Also read" : "Not read:"} ${midName(partName(p))}${period ? ` (${period})` : ""}${p.reads ? `: ${partLine(p)}` : ""}.`;
    });
}

/** A name inside a sentence: lower-case first letter, unless it is a proper name or an
 * acronym ("Sage 300 invoices", "PO lines", "Outlook mail" stay as they are). */
export function midName(n: string): string {
  if (!n || /^[A-Z]{2}/.test(n) || /^(?:Outlook|Microsoft|SharePoint|Sage|Business Central|Portal|FileMaker|Mission Control|Teams)\b/.test(n)) return n;
  return n[0].toLowerCase() + n.slice(1);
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

/** Suppress only an exact copy of the chart's Table view. Keep the written
 * table if it carries other dates, units, citations, or more precise values. */
export function sameAsChart(head: string[], rows: string[][], charts: AskChart[]): boolean {
  return charts.some((chart) => {
    if (chart.panels?.length || chart.kind === "table" || chart.labels.length < 2 || rows.length !== chart.labels.length) return false;
    const table = chartToTable(chart);
    if (head.length !== table.columns.length || !head.every((name, j) => name === table.columns[j])) return false;
    return rows.every((row, i) => row.length === head.length && row.every((text, j) => {
      const cell = table.rows[i][j];
      if (typeof cell !== "number") return text === (cell ?? "");
      const shown = formatChartTableNumber(cell, chart.currency);
      // A rounded display can agree with the written number even when the values differ.
      return text === shown && Number(shown.split(" ")[0].replaceAll(",", "")) === cell;
    }));
  });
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
      <div className={muted ? "min-w-0 max-w-full space-y-3 text-muted" : "min-w-0 max-w-full space-y-3"} data-answer-prose="" data-testid="simple-answer-text">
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
    <div className={muted ? "min-w-0 max-w-full space-y-3 text-muted" : "min-w-0 max-w-full space-y-3"} data-answer-prose="" data-testid="simple-answer-text">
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
  for (const t of answer.cited ?? []) if ((t.query || t.work) && t.measure?.id) viaMeasure.add(t.measure.id);
  for (const d of answer.definitions ?? []) {
    if (!viaMeasure.has(d.id)) add(`Used ${ownedBy(d.owner)} definition of ${d.name}.`);
  }
  for (const [ci, t] of (answer.cited ?? []).entries()) {
    citedAt = ci;
    // a statement's read (its ``work``; its text is not sent to staff, owner 12-09), never a search
    if (!t.query && !t.work) continue;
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
  // a chart pins its statement; a table pins by the result the answer cited (``sql://<id>``)
  // and the answer's own plain words for it: the statement stays on the server
  const table = (answer.cited ?? []).find((t) => !!t.result);
  const sql = chart?.sql || null;
  if (!sql && !table?.result) return null;
  const title = (chart?.title || table?.described || table?.about || answer.question || "Pinned answer").slice(0, 160);
  const pin = async () => {
    if (state === "saving") return;
    setState("saving");
    try {
      const source = sql ? { sql } : { result: table!.result!, ...(table?.described ? { described: table.described.slice(0, 600) } : {}) };
      const created = await saveInsight({ title, question: (answer.question || "").slice(0, 2000), ...source, chart: chart ? pinChartSpec(chart) : { kind: "table" } as Parameters<typeof saveInsight>[0]["chart"], schedule: "", notify: "never" });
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

/** Save keeps this chat in the sidebar's Pinned list (the one place the app lists what a
 * person kept; the same list the header's "Pin to sidebar" writes), so Save always does what
 * it says (owner 12-09: "the Save button does nothing"). */
function SaveAnswerButton({ question, conversationId, className }: { question: string; conversationId?: string | null; className: string }) {
  const { state } = useAuth();
  const { tell } = useW();
  const { isPinned, toggle } = useSidebarPins(readerKeyFromAuth(state.status === "signed-in" ? state.me : null));
  const clean = question.trim();
  if (!clean || !conversationId) return null;
  const id = `ask:${conversationId}`;
  const href = `/ask?c=${encodeURIComponent(conversationId)}`;
  const on = isPinned(id) || isPinned(href);

  return (
    <button
      type="button"
      aria-pressed={on}
      aria-label={on ? "Remove from your sidebar" : "Save to your sidebar"}
      title={on ? "Saved in your sidebar" : "Save to your sidebar"}
      data-testid="answer-save-btn"
      onClick={() => {
        const res = toggle({ id, label: clean.slice(0, 72), href, kind: "ask" });
        if (res.limitReached) {
          tell({ text: `Your sidebar holds ${SIDEBAR_PINS_MAX} saved items. Remove one to save another.` });
          return;
        }
        tell({ text: res.pinned ? "Saved to your sidebar." : "Removed from your sidebar." });
      }}
      className={`${className}${on ? " border-border bg-surface-2/80 text-fg" : ""}`}
    >
      <Bookmark className={`size-3.5 shrink-0${on ? " fill-current" : ""}`} strokeWidth={2} aria-hidden />
      <span>{on ? "In your sidebar" : "Save to sidebar"}</span>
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

// Move the same actions between the phone row and the desktop menu, without
// duplicating buttons, keyboard stops or subscriptions to saved conversations.
const phoneFooter = () => window.matchMedia?.("(max-width: 767px)").matches ?? false;
function watchFooterWidth(update: () => void) {
  const media = window.matchMedia?.("(max-width: 767px)");
  media?.addEventListener("change", update);
  return () => media?.removeEventListener("change", update);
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
  onAskAgain,
  onOpenArtifact,
  activeArtifactId,
  noteRecord,
  showNote = false,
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
  progress?: ReactNode;
  onAsk?: (q: string) => void;
  onDeeper?: () => void;
  onRetry?: () => void;
  /** A finished answer asked again as it was (its scope, context and files), as a new turn;
   * this answer stays as it is. */
  onAskAgain?: () => void;
  onOpenArtifact?: (artifact: CanvasArtifact) => void;
  activeArtifactId?: string | null;
  noteRecord?: string;
  showNote?: boolean;
  priorEvidence?: NonNullable<Answer["evidence"]>;
  priorRecords?: ReadonlySet<string>;
}) {
  const viewing = useViewingAs();
  // the answer itself opened as a living document (Edit as document)
  const [docOpen, setDocOpen] = useState(false);
  // written out from the top as it comes (``useReveal``: the reply reaches the browser whole).
  // While still in "thinking" phase without a final answer, keep any narration inside Progress rather than leaking CoT outside.
  // the work reading again after words were shown as the answer: those words stay where
  // they were, dimmed and said to be a draft, until new words come (owner 12-09: "half the
  // answer appears, then it goes away")
  const draft = !answer && thinking && !!streamed.trim();
  // words of a run that failed or was stopped before its answer: never final, so dimmed the
  // same way (the turn's error or notice is said under them)
  const unfinished = !answer && !busy && !!streamed.trim();
  const visibleSourceText = answer
    ? answer.direct_answer
    : thinking && !draft
      ? ""
      : withoutChartBlocks(streamed);
  const text = useReveal(visibleSourceText, busy);
  const ask = useAskWorkspace();
  const narrow = useSyncExternalStore(watchFooterWidth, phoneFooter, () => false);
  const inlineActions = !ask || narrow;
  const desktop = useDesktopShell();
  const [draftPickOpen, setDraftPickOpen] = useState(false);
  const [moreOpen, setMoreOpen] = useState(false);
  const [morePlacement, setMorePlacement] = useState<"up" | "down">("up");
  const [noteOpen, setNoteOpen] = useState(false);
  const [noteSavedKind, setNoteSavedKind] = useState<"fact" | "instruction" | null>(null);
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
      setDraftPickOpen(false);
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
      if (e.key === "Escape") {
        setMoreOpen(false);
        moreButtonRef.current?.focus();
      }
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
  // Inline charts in Brief come strictly from intentional server-provided charts (never auto-synthesized from intermediate lookup tables).
  const activeCharts = (answer?.charts && answer.charts.length > 0 ? answer.charts : charts) ?? [];
  const chartQuestion = answer?.question ?? question;
  const pinnableChart = activeCharts.find((c) => !!c.sql);
  const followUps = (answer?.follow_ups ?? []).filter((q) => typeof q === "string" && q.trim().length > 0);
  const stepRead = answer ? stepsOf(answer) : { steps: [] as string[], stepOf: new Map<number, number>() };
  const sqlSources = cited.filter((t) => !!t.query);
  const answerQuestion = (answer?.question || question || "").trim();
  const artifacts = (!busy || activeCharts.length > 0) && !answer?.clarify && !answer?.assistant_unavailable
    ? artifactsFromAnswer(answer, activeCharts, answerQuestion, turnId ?? answer?.answer_id ?? "turn")
    : [];
  const chartArtifact = artifacts.find((a) => a.kind === "chart") ?? null;
  const openChartPanel = onOpenArtifact && chartArtifact ? () => onOpenArtifact(chartArtifact) : undefined;
  const chartPanelActive = Boolean(chartArtifact && activeArtifactId === chartArtifact.id);
  const hasStructuredOptions = useMemo(
    () => Boolean(!busy && answer?.direct_answer && parseStructuredOptions(answer.direct_answer)),
    [busy, answer?.direct_answer],
  );
  // the table the answer shows the person (one it wrote): only then do the CSV actions apply
  // (12-15 walk: Copy CSV, Download CSV and Export to Excel on an answer with no table, which
  // exported the rows a query read behind it)
  const primaryTable = useMemo(() => {
    if (busy || !answer || answer.clarify || answer.assistant_unavailable) return null;
    // a table it wrote, else its chart's data (the rows its queries read are not shown)
    return extractAllTables({ ...answer, cited: [] }, answerQuestion || undefined, undefined, undefined)[0] ?? null;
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

  const inspectData = answer?.inspect && answer.inspect.status !== "not_checked" ? answer.inspect : null;
  const cleanInspect = useMemo(() => {
    if (!inspectData) return null;
    const cleanedPlain = (inspectData.plain || "")
      .replace(/\s*\(see each under the answer\)/gi, "")
      .replace(/\s{2,}/g, " ")
      .trim();
    return { ...inspectData, plain: cleanedPlain || inspectData.plain };
  }, [inspectData]);

  // the emails the answer drafted (its ```email blocks): Draft email opens one as written
  const emailDrafts = answer?.email_drafts ?? [];
  const openEmailDraft = async (which?: number) => {
    if (!answer || emailBusy) return;
    setMoreOpen(false);
    setDraftPickOpen(false);
    setEmailBusy(true);
    setEmailError(null);
    setEmailNote(null);
    const drafted = which !== undefined ? emailDrafts[which] : undefined;
    try {
      const got = await prepareEmailDraft(
        drafted
          ? {
              // the email as the answer wrote it: its subject, recipients and body; with no
              // address on record the card proposes no recipient
              title: (drafted.subject || answer.question || "Workbench answer").trim().slice(0, 200),
              summary: "",
              to: (drafted.to ?? [])[0] ?? null,
              also_to: (drafted.to ?? []).slice(1),
              cc: drafted.cc ?? [],
              body: drafted.body,
              format: "docx",
              attach_file: false,
            }
          : {
              title: (answer.question || "Workbench answer").trim(),
              summary: normalizeCurrencyTrailingZeros(answer.direct_answer || ""),
              charts: (answer.charts ?? []).length > 0 ? ((answer.charts ?? []) as unknown as Record<string, unknown>[]) : undefined,
              citations: cited
                .filter((t) => t.query)
                .map((t) => ({ label: t.about, sql: t.query, count: t.records ?? t.rows?.length ?? 0 })),
              format: (answer.charts ?? []).length > 0 ? "xlsx" : "docx",
              attach_file: false,
            },
      );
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

  // the sources numbered as the marks in the answer's text; a number, a figure, How I got this
  // or a made item opens the one panel beside the answer (owner 12-09, layout A with C's panel)
  const orderedSources = useMemo(() => orderSources(answer?.evidence ?? []), [answer?.evidence]);
  const citeScope = answer?.answer_id ?? "";
  const isFigure = useCallback(
    (f: string) => !(knownRecords && recordIndexKeys(f).some((k) => knownRecords.has(k))),
    [knownRecords],
  );
  const { markedText, figureLinks } = useMemo(() => {
    const figureLinks: FigureLinks = new Map();
    const markedText = !text || busy ? text
      : answerMarks(text, orderedSources, hasStructuredOptions ? false : isFigure, figureLinks);
    return { markedText, figureLinks };
  }, [text, busy, orderedSources, hasStructuredOptions, isFigure]);
  // anything How I got this would show: its link is offered only then
  const hasContext = !!answer && (orderedSources.length > 0 || (answer.cited ?? []).length > 0 || !!answer.sources_left_out
    || [answer.extras?.why, answer.extras?.assumptions, answer.extras?.also_found, answer.inspect?.not_stated, answer.definitions, answer.coverage, answer.check?.disagrees]
      .some((x) => (x?.length ?? 0) > 0) || !!answer.inspect?.coverage || !!answer.checked?.why);
  const openContext = (view: ContextView) => {
    if (!answer) return;
    const ctx: AnswerContext = {
      answer,
      sources: orderedSources,
      steps: stepRead.steps,
      stepOf: stepRead.stepOf,
      readNotes: readNotes(answer),
      view,
      onReviewEmail: viewing ? undefined : (i) => void openEmailDraft(i),
    };
    const art: CanvasArtifact = {
      id: `ctx:${answer.answer_id}:${viewKey(view)}:${Date.now()}`,
      kind: "context",
      title: viewTitle({ answer, sources: orderedSources }, view),
      subtitle: "",
      question: answerQuestion,
      context: ctx,
    };
    if (onOpenArtifact) onOpenArtifact(art);
    else setOwnPanel(art);
  };
  // with no panel beside the answer (an answer shown outside the Ask page) it opens as a sheet
  const [ownPanel, setOwnPanel] = useState<CanvasArtifact | null>(null);
  const openRef = useRef(openContext);
  openRef.current = openContext;
  useEffect(() => {
    const onSource = (e: Event) => {
      const d = (e as CustomEvent<{ scope: string; n: number; group?: number[] }>).detail;
      if (d && citeScope && d.scope === citeScope) openRef.current({ k: "source", n: d.n, group: d.group });
    };
    const onFigure = (e: Event) => {
      const d = (e as CustomEvent<FigureClick>).detail;
      if (!d || !citeScope || d.scope !== citeScope) return;
      const group = clickedSources(figureLinks, d.figure, d.button);
      openRef.current({ k: "figure", figure: d.figure, group });
    };
    window.addEventListener("workbench:show-source", onSource);
    window.addEventListener("workbench:show-figure", onFigure);
    return () => {
      window.removeEventListener("workbench:show-source", onSource);
      window.removeEventListener("workbench:show-figure", onFigure);
    };
  }, [citeScope, figureLinks]);
  const openMade = activeArtifactId?.startsWith(`ctx:${citeScope}:`) ? activeArtifactId.slice(`ctx:${citeScope}:`.length).replace(/:\d+$/, "") : null;

  const canExport = !!answer && !answer.clarify && Boolean(answer.direct_answer || cited.length > 0 || (answer.charts ?? []).length > 0);

  // the answer's opening paragraph, then what it made (an email, a draft, a file) as cards that
  // open in the panel, then the rest; an opening that is no plain paragraph keeps the cards first
  const split = useMemo(() => {
    const t = markedText ?? "";
    const cut = t.indexOf("\n\n");
    const lead = cut > 0 ? t.slice(0, cut) : t;
    const plain = lead.trim() && !/^\s*(?:[|>#`]|[-*•]\s|\d+[.)]\s)/.test(lead) && !/\[\[chart:\d+\]\]/.test(lead);
    return plain ? { lead, rest: cut > 0 ? t.slice(cut + 2) : "" } : { lead: "", rest: t };
  }, [markedText]);
  // a made file opens in the side panel, the same deliverable as when the answer ended and
  // after a reload (12-15: a card opened a full page, a reload drew an editable grid in the
  // chat, the end of the answer opened the panel: three views of one workbook)
  const openCard = (v: ContextView) => {
    const doc = v.k === "file" ? answer?.documents?.[v.i] : undefined;
    // with no side panel beside the answer (an answer outside Ask) its own sheet shows it
    if (!doc || !doc.download_url || !onOpenArtifact) return openContext(v);
    onOpenArtifact(fileArtifact(doc, answerQuestion));
  };
  const openFileIndex = (answer?.documents ?? []).findIndex((d) => activeArtifactId === `doc:${d.download_url}`);
  const made = answer && !busy
    ? <MadeCards answer={answer} open={openFileIndex >= 0 ? viewKey({ k: "file", i: openFileIndex }) : openMade} onOpen={openCard} />
    : null;
  const answerText = (t: string, withCharts: boolean) => (
    <AnswerText
      text={t}
      charts={withCharts ? activeCharts : []}
      chartQuestion={chartQuestion}
      onOpenChartPanel={openChartPanel}
      chartPanelActive={chartPanelActive}
      onChooseOption={onAsk}
      knownRecords={knownRecords}
    />
  );

  const briefBody = answer?.assistant_unavailable ? (
    <ErrorNotice
      message={(answer.direct_answer || "The assistant could not finish this answer.").trim()}
      tone="notice"
      onRetry={onRetry}
    />
  ) : (
    <>
      {draft && text && (
        <p className="text-[12px] text-muted" data-testid="answer-draft-note">
          Still working: this draft may change before the answer is final.
        </p>
      )}
      {text ? (
        <div
          className={cn("space-y-4", (draft || unfinished) && "opacity-70")}
          data-answer-complete={answer && !busy && text === visibleSourceText ? "" : undefined}
          data-testid={draft || unfinished ? "answer-draft" : undefined}
        >
        <CiteScope.Provider value={citeScope}>
          {split.lead && <div className="answer-lead">{answerText(split.lead, false)}</div>}
          {made}
          {split.rest && answerText(split.rest, true)}
          {!split.rest && activeCharts.length > 0 && (
            <AnswerCharts charts={activeCharts} question={chartQuestion} onOpenPanel={openChartPanel} panelActive={chartPanelActive} />
          )}
        </CiteScope.Provider>
        </div>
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
          {made}
          {busy && !progress && <p className="text-[13px] text-muted">{status ?? "Working on it"}</p>}
        </>
      )}
      {answer && hasExtras(answer.extras) && (
        <CiteScope.Provider value={citeScope}>
          <AnswerExtras extras={answer.extras} mark={(t) => citationMarks(t, orderedSources)} />
        </CiteScope.Provider>
      )}
      {answer && (answer.work_items ?? []).length > 0 && <WorkItems groups={answer.work_items ?? []} />}
      {busy && !progress && text && status && <p className="text-[12px] text-muted">{status}</p>}
      {answer && (answer.attachments ?? []).length > 0 && <AttachmentNotes items={answer.attachments ?? []} />}
      {answer && (answer.not_found ?? []).length > 0 && (
        <GapList items={answer.not_found ?? []} testId="simple-gaps" className="space-y-1 text-[12.5px] text-muted" />
      )}
      {cleanInspect && cleanInspect.status === "disagrees" && <InspectLine inspect={cleanInspect} />}
      {answer && (answer.proposals ?? []).length > 0 && <ProposalCards proposals={answer.proposals} />}
      {answer && (answer.documents ?? []).some((d) => (d.changes ?? []).length > 0) && (
        <div className="space-y-2" data-testid="document-changes">
          {(answer.documents ?? []).filter((d) => (d.changes ?? []).length > 0).map((d) => (
            <div key={d.download_url} className="border-l border-border pl-3 text-[13px]">
              <p className="text-muted">
                {(answer.documents ?? []).length > 1 ? `${d.name}: ` : ""}{(d.changes ?? []).length === 1 ? "1 change" : `${(d.changes ?? []).length} changes`} from the original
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
          ))}
        </div>
      )}
      {answer && (answer.prepared ?? []).length > 0 && <PreparedChanges ids={answer.prepared ?? []} />}
    </>
  );

  const directSources = ask && desktop && !!onOpenArtifact && orderedSources.length > 0;
  const sourceCount = orderedSources.length + (orderedSources.length === 1 ? " source" : " sources");
  const contextAction = answer && !answer.clarify && hasContext && (
    <div className="ask-evidence-actions inline-flex items-center">
      <button
        type="button"
        onClick={() => openContext({ k: "how" })}
        data-testid="answer-how-open"
        className={cn(UTIL_BTN, ask && "md:mr-1 md:pl-1")}
        title="How I got this"
      >
        How I got this{" "}
        {!inlineActions && !directSources && orderedSources.length > 0 && (
          <span className="text-[12px] font-normal text-muted"> · {sourceCount}</span>
        )}
      </button>
      {directSources && (
        <button
          type="button"
          data-testid="answer-sources-open"
          className={UTIL_BTN}
          onClick={() => openContext({ k: "how", section: "sources" })}
        >
          <FileText aria-hidden className="size-4" />
          {sourceCount}
        </button>
      )}
    </div>
  );
  const actionClass = inlineActions ? UTIL_BTN : MENU_ITEM_BTN;
  const secondaryActions = answer && !answer.clarify && (
    <>
      {canExport && !viewing && (
        <div className={inlineActions ? "relative inline-flex items-center" : "flex flex-col"}>
          <button
            type="button"
            // one email drafted: it opens; several: pick which (each as the answer wrote it)
            onClick={() => (emailDrafts.length > 1 ? setDraftPickOpen((v) => !v) : void openEmailDraft(emailDrafts.length === 1 ? 0 : undefined))}
            disabled={emailBusy}
            aria-haspopup={emailDrafts.length > 1 ? "menu" : undefined}
            aria-expanded={emailDrafts.length > 1 ? draftPickOpen : undefined}
            data-testid="email-draft-btn"
            className={actionClass}
          >
            <Mail className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            <span>{emailBusy ? "Drafting" : "Draft email"}</span>
          </button>
          {draftPickOpen && emailDrafts.length > 1 && (
            <div role="menu" data-testid="email-draft-menu" className={inlineActions ? "absolute bottom-full left-0 z-50 mb-1.5 flex w-72 flex-col gap-0.5 rounded-xl border border-border bg-raised p-1 shadow-pop" : "ml-3 flex flex-col gap-0.5 border-l border-border pl-1"}>
              {emailDrafts.map((d, i) => (
                <button key={i} type="button" role="menuitem" onClick={() => void openEmailDraft(i)} className={MENU_ITEM_BTN}>
                  <Mail className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                  <span className="min-w-0 truncate">{d.subject || "Email"}{d.to?.[0] ? ` (to ${d.to[0]})` : ""}</span>
                </button>
              ))}
            </div>
          )}
        </div>
      )}
      {canExport && !viewing && !answer.clarify && (answer.direct_answer ?? "").trim() && (
        <button type="button" onClick={() => { setDocOpen(true); setMoreOpen(false); }} aria-pressed={docOpen} data-testid="edit-as-document" className={actionClass}>
          <FileText className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
          <span>Edit as document</span>
        </button>
      )}
      <SaveAnswerButton question={answerQuestion} conversationId={answer.conversation_id} className={actionClass} />
      <ShareAnswerButton conversationId={answer.conversation_id} answer={answer} question={answerQuestion} className={actionClass} />
    </>
  );

  return (
    <article className="ask-answer min-w-0 max-w-full space-y-4 [overflow-wrap:anywhere]" aria-busy={busy} data-testid="simple-answer">
      {progress}
      {briefBody}
      {answer && !busy && !viewing && (answer.documents ?? []).map((d) => {
        const fid = wordFileId(d);
        return fid ? <LivingDoc key={fid} origin={{ file_id: fid, conversation_id: answer.conversation_id ?? null }} name={d.name} quietIfNotFound /> : null;
      })}
      {docOpen && answer && !viewing && (
        <LivingDoc
          origin={{ markdown: answer.direct_answer, answer_id: answer.answer_id, conversation_id: answer.conversation_id ?? null }}
          name={answerQuestion || "Answer"}
          onClose={() => setDocOpen(false)}
        />
      )}
      {answer && !answer.assistant_unavailable && (
        <footer className="ask-footer-bar flex flex-wrap items-center gap-1 border-t border-border/60 pt-2.5" data-testid="simple-answer-footer">
          {!inlineActions && contextAction}
          {!answer.clarify && (
            <CopyMarkdownButton
              answer={answer}
              question={answerQuestion}
              label="Copy"
              copiedLabel="Copied"
              className={cn(UTIL_BTN, ask && "md:[&>span]:sr-only")}
            />
          )}
          {inlineActions && <>{secondaryActions}{contextAction}</>}
          {!answer.clarify && (
            <div ref={moreRef} className="relative inline-flex items-center">
              <button
                ref={moreButtonRef}
                type="button"
                onClick={toggleMore}
                aria-expanded={moreOpen}
                data-testid="answer-more-actions"
                aria-haspopup={ask ? undefined : "menu"}
                title={ask ? "More actions" : undefined}
                className={`${UTIL_BTN}${ask ? " md:[&>span]:sr-only" : ""}${moreOpen ? " border-border bg-surface-2 text-fg" : ""}`}
              >
                <Ellipsis className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                <span>More</span>
              </button>
              {moreOpen && (
                <div
                  role={ask ? "group" : "menu"}
                  aria-label={ask ? "More actions" : undefined}
                  data-testid="answer-more-menu"
                  data-placement={morePlacement}
                  className={cn(
                    "absolute left-0 z-50 flex max-h-[min(340px,calc(100vh-120px))] w-56 flex-col gap-0.5 overflow-y-auto rounded-xl border border-border bg-raised p-1 shadow-pop",
                    morePlacement === "down" ? "top-full mt-1.5" : "bottom-full mb-1.5",
                  )}
                >
                  {!inlineActions && (
                    <>
                      {secondaryActions}
                      <div className="my-1 border-t border-border/70" />
                    </>
                  )}
                  {onAsk && followUps.map((q) => (
                    <button key={q} type="button" onClick={() => { setMoreOpen(false); onAsk(q); }} className={MENU_ITEM_BTN} data-testid="simple-follow-up">
                      <CornerDownRight className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                      <span className="min-w-0 truncate">{q}</span>
                    </button>
                  ))}
                  {onAsk && followUps.length > 0 && <div className="my-1 border-t border-border/70" />}
                  <CopyMarkdownButton
                    answer={answer}
                    question={answerQuestion}
                    label="Copy Markdown"
                    copiedLabel="Copied Markdown"
                    testId="answer-copy-md-menu"
                    className={MENU_ITEM_BTN}
                  />
                  <ShareAnswerItems answer={answer as unknown as Parameters<typeof ShareAnswerItems>[0]["answer"]} className={MENU_ITEM_BTN} />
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
                  {canExport && (primaryTable || activeCharts.length > 0) && (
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
                  {(showNote || sqlSources.length > 0 || onDeeper || onAskAgain) && (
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
                  {onAskAgain && (
                    <button
                      type="button"
                      onClick={() => {
                        setMoreOpen(false);
                        onAskAgain();
                      }}
                      data-testid="answer-ask-again"
                      className={MENU_ITEM_BTN}
                      title="Ask the same question again; this answer stays as it is"
                    >
                      <RotateCw className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                      <span>Ask again</span>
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
          <div className={ask ? "ask-answer-feedback ml-auto flex items-center gap-1 md:contents" : "ml-auto flex items-center gap-1"}>
            <Feedback answerId={answer.answer_id} />
          </div>
          {noteOpen && showNote && (
            <SaveInstructionPanel
              record={noteRecord}
              onClose={() => setNoteOpen(false)}
              onSaved={(k) => setNoteSavedKind(k)}
            />
          )}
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
      {ownPanel?.context && (
        <Sheet open onOpenChange={(v) => { if (!v) setOwnPanel(null); }} title={ownPanel.title} bodyClassName="p-0">
          <AnswerContextPanel ctx={ownPanel.context} openKey={ownPanel.id} />
        </Sheet>
      )}
    </article>
  );
}
