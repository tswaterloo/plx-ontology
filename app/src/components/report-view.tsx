"use client";

import { useEffect, useMemo, useRef, useState, type RefObject } from "react";
import { AnswerCharts } from "@/components/answer-chart";
import type { AskChart } from "@/components/ask-answer-helpers";
import {
  getInstructReport,
  type InstructReport,
  type ReportCell,
  type ReportColumn,
  type ReportFigure,
  type ReportSection,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { safeHref } from "@/lib/format";

/** Rows a table shows before its "Show all" switch; every row is one click away. */
export const REPORT_FIRST_ROWS = 200;

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const NUMERIC = new Set(["integer", "number", "money", "percent"]);

function groupDigits(whole: string): string {
  return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
}

/** A decimal text ("-12345.678") shown with `places` decimals and grouped digits, without
 *  going through a float (money stays exact). */
export function fixed(text: string, places: number): string {
  const m = /^(-?)(\d*)(?:\.(\d*))?$/.exec(text.trim());
  if (!m) return text;
  const [, sign, intPart = "0", frac = ""] = m;
  let digits = (intPart || "0") + frac.padEnd(places + 1, "0").slice(0, places);
  const roundUp = Number(frac.padEnd(places + 1, "0")[places] ?? "0") >= 5;
  if (roundUp) {
    const arr = digits.split("").map(Number);
    let i = arr.length - 1;
    while (i >= 0) {
      if (arr[i] === 9) {
        arr[i] = 0;
        i -= 1;
      } else {
        arr[i] += 1;
        break;
      }
    }
    digits = (i < 0 ? "1" : "") + arr.join("");
  }
  const whole = places ? digits.slice(0, digits.length - places) : digits;
  const tail = places ? `.${digits.slice(digits.length - places)}` : "";
  const shown = groupDigits(whole.replace(/^0+(?=\d)/, "") || "0") + tail;
  return sign && /[1-9]/.test(shown) ? `-${shown}` : shown;
}

function decimalsOf(text: string): number {
  const frac = text.split(".")[1] ?? "";
  return Math.min(frac.length > 2 ? frac.replace(/0+$/, "").length : frac.length, 4);
}

/** A cell as the reader sees it, from its column's type: the same words the workbook shows. */
export function shownCell(cell: ReportCell | number | undefined, col: Pick<ReportColumn, "type">, places?: number): string {
  if (cell === null || cell === undefined) return "";
  if (typeof cell === "object") return cell.text;
  const text = String(cell);
  const isNumber = /^-?\d+(\.\d+)?$/.test(text);
  if (NUMERIC.has(col.type) && isNumber) {
    if (col.type === "percent") {
      const pct = fixed(String(Number(text) * 100), 1);
      return `${pct}%`;
    }
    if (col.type === "money") return fixed(text, 2);
    if (col.type === "integer") return fixed(text, 0);
    return fixed(text, places ?? decimalsOf(text));
  }
  if (col.type === "date") {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(text);
    if (m) return `${Number(m[3])} ${MONTHS[Number(m[2]) - 1]} ${m[1]}`;
  }
  return text;
}

function headerOf(col: ReportColumn): string {
  if (col.type === "money" && col.currency && !col.name.toLowerCase().includes(col.currency.toLowerCase())) {
    return `${col.name} (${col.currency})`;
  }
  return col.name;
}

function columnPlaces(section: ReportSection, c: number): number {
  let most = 0;
  for (const r of section.rows) {
    const v = r[c];
    if (typeof v === "string" && /^-?\d+\.\d+$/.test(v)) most = Math.max(most, decimalsOf(v));
  }
  return Math.min(most, 4);
}

function Figure({ f }: { f: ReportFigure }) {
  const value = shownCell(f.value as ReportCell, { type: (f.type as ReportColumn["type"]) ?? "text" });
  return (
    <div className="border-t border-border py-2" data-testid="report-figure">
      <dt className="text-[12px] text-muted">{f.label}</dt>
      <dd className="mt-0.5 text-[18px] font-semibold tabular-nums text-fg">
        {value}
        {f.currency ? <span className="ml-1 text-[12px] font-normal text-muted">{f.currency}</span> : null}
      </dd>
      {f.note ? <dd className="mt-0.5 text-[12px] text-muted">{f.note}</dd> : null}
    </div>
  );
}

function SectionTable({ section }: { section: ReportSection }) {
  const [all, setAll] = useState(false);
  const places = useMemo(() => section.columns.map((_, c) => columnPlaces(section, c)), [section]);
  const rows = all ? section.rows : section.rows.slice(0, REPORT_FIRST_ROWS);
  const totals = section.totals ?? {};
  const hasTotals = Object.keys(totals).length > 0;
  const labelCol = section.columns.findIndex((_, c) => !(String(c) in totals));
  return (
    <section className="report-section mt-8 break-inside-avoid-page" data-testid="report-section">
      <h2 className="text-[15px] font-semibold text-fg">{section.title || section.name}</h2>
      {section.note || section.totals_note ? (
        <p className="mt-1 max-w-[80ch] text-[12px] text-muted">{[section.note, section.totals_note].filter(Boolean).join(" ")}</p>
      ) : null}
      <div className="mt-3 max-h-[70vh] overflow-auto print:max-h-none print:overflow-visible">
        <table className="w-full border-collapse text-[12px] print:text-[8.5px]">
          <thead>
            <tr className="border-b-2 border-fg/70">
              {section.columns.map((col, c) => (
                <th
                  key={c}
                  scope="col"
                  className={cn(
                    "sticky top-0 z-[1] bg-[var(--w-page,#fff)] px-2 py-1.5 align-bottom font-semibold text-fg print:static",
                    NUMERIC.has(col.type) ? "text-right" : "text-left",
                  )}
                >
                  {headerOf(col)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.map((row, r) => (
              <tr key={r} className="border-b border-border/70">
                {section.columns.map((col, c) => {
                  const cell = row[c] ?? null;
                  const text = shownCell(cell, col, places[c]);
                  const href = cell && typeof cell === "object" ? safeHref(cell.url) : null;
                  return (
                    <td
                      key={c}
                      className={cn(
                        "px-2 py-1 align-top text-fg",
                        NUMERIC.has(col.type) ? "whitespace-nowrap text-right tabular-nums" : "text-left",
                        (col.type === "date" || col.type === "id" || text.length <= 24) && "whitespace-nowrap",
                        col.type === "text" && text.length > 60 && "min-w-[24ch] max-w-[56ch]",
                      )}
                    >
                      {href ? (
                        <a href={href} target="_blank" rel="noreferrer" className="underline decoration-border-strong underline-offset-2">
                          {text}
                        </a>
                      ) : (
                        text
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
          {hasTotals && (
            <tfoot>
              <tr className="border-t border-fg/50 border-b-[3px] border-b-fg/70 font-semibold" data-testid="report-total">
                {section.columns.map((col, c) => (
                  <td key={c} className={cn("px-2 py-1.5", NUMERIC.has(col.type) ? "whitespace-nowrap text-right tabular-nums" : "text-left")}>
                    {String(c) in totals ? shownCell(totals[String(c)], col, places[c]) : c === labelCol ? "Total" : ""}
                  </td>
                ))}
              </tr>
            </tfoot>
          )}
        </table>
      </div>
      {section.rows.length > REPORT_FIRST_ROWS && (
        <button
          type="button"
          onClick={() => setAll((v) => !v)}
          className="mt-2 text-[12px] text-muted underline underline-offset-2 hover:text-fg print:hidden"
        >
          {all ? `Show the first ${REPORT_FIRST_ROWS}` : `Show all ${section.rows.length.toLocaleString("en-US")} rows`}
        </button>
      )}
    </section>
  );
}

/** A made document as a report page: key figures, notes, every table and chart, and where
 *  the numbers come from, drawn from the document's structured model in one design. */
/** How every element above the report is laid flat while it prints: no panel, scroll box or
 *  fixed height, so every page of the report prints (inline and important: the app shell's own
 *  layered styles cannot win over it). */
const PRINT_FLAT: [string, string][] = [
  ["overflow", "visible"], ["height", "auto"], ["min-height", "0"], ["max-height", "none"],
  ["width", "auto"], ["max-width", "none"], ["position", "static"], ["margin", "0"], ["padding", "0"],
  ["border", "0"], ["border-radius", "0"], ["box-shadow", "none"], ["background", "#fff"],
  ["transform", "none"], ["backdrop-filter", "none"], ["filter", "none"],
];

/** While the page prints: the report alone, every element above it flat, the rest hidden;
 *  put back as it was after. */
function usePrintAlone(ref: RefObject<HTMLElement | null>) {
  useEffect(() => {
    let saved: [HTMLElement, string | null][] = [];
    const flat = () => {
      const el = ref.current;
      if (!el || saved.length) return;
      for (let a = el.parentElement, from: Element = el; a; from = a, a = a.parentElement) {
        saved.push([a, a.getAttribute("style")]);
        for (const [k, v] of PRINT_FLAT) a.style.setProperty(k, v, "important");
        for (const sib of Array.from(a.children)) {
          if (sib !== from && sib instanceof HTMLElement && !["SCRIPT", "STYLE", "LINK"].includes(sib.tagName)) {
            saved.push([sib, sib.getAttribute("style")]);
            sib.style.setProperty("display", "none", "important");
          }
        }
      }
    };
    const restore = () => {
      for (const [node, style] of saved.reverse()) {
        if (style === null) node.removeAttribute("style");
        else node.setAttribute("style", style);
      }
      saved = [];
    };
    window.addEventListener("beforeprint", flat);
    window.addEventListener("afterprint", restore);
    return () => {
      window.removeEventListener("beforeprint", flat);
      window.removeEventListener("afterprint", restore);
      restore();
    };
  }, [ref]);
}

export function ReportView({ report }: { report: InstructReport }) {
  const ref = useRef<HTMLElement>(null);
  usePrintAlone(ref);
  const download = safeHref(report.download_url);
  const asOf = report.as_of ? shownCell(report.as_of, { type: "date" }) : "";
  return (
    <article ref={ref} className="report-page mx-auto max-w-[1100px] px-6 py-8 text-fg print:max-w-none print:px-0 print:py-0" data-report data-testid="report-view">
      <header className="border-b border-border pb-4">
        <h1 className="text-[22px] font-semibold leading-tight">{report.title || report.name}</h1>
        {report.subtitle ? <p className="mt-1 text-[13px] text-muted">{report.subtitle}</p> : null}
        {(report.summary ?? []).length > 0 && (
          <div className="mt-3 max-w-[80ch] space-y-1" data-testid="report-summary">
            {(report.summary ?? []).map((t, i) => (
              <p key={i} className={i === 0 ? "text-[15px] font-medium leading-snug text-fg" : "text-[13px] text-muted"}>
                {t}
              </p>
            ))}
          </div>
        )}
        <div className="mt-2 flex flex-wrap items-baseline gap-x-5 gap-y-1 text-[12px] text-muted">
          {asOf ? <span>Data as of {asOf}</span> : null}
          {download ? (
            <a href={download} download={report.name} className="underline underline-offset-2 hover:text-fg print:hidden">
              Download the {report.kind === "xlsx" ? "Excel workbook" : "file"}
            </a>
          ) : null}
          <button type="button" onClick={() => window.print()} className="underline underline-offset-2 hover:text-fg print:hidden">
            Print or save as PDF
          </button>
        </div>
      </header>

      {report.figures.length > 0 && (
        <dl className="mt-6 grid grid-cols-1 gap-x-8 sm:grid-cols-2 lg:grid-cols-3" data-testid="report-figures">
          {report.figures.map((f, i) => (
            <Figure key={i} f={f} />
          ))}
        </dl>
      )}

      {report.charts.length > 0 && (
        <section className="mt-8 break-inside-avoid-page" data-testid="report-charts">
          <AnswerCharts charts={report.charts as unknown as AskChart[]} caption hideFooter everyBar />
        </section>
      )}

      {report.sections.map((s, i) =>
        s.rows.length ? (
          <SectionTable key={i} section={s} />
        ) : (
          <p key={i} className="mt-6 text-[12px] text-muted">
            {s.title || s.name}: no rows on record.
          </p>
        ),
      )}


      {(report.next_steps ?? []).length > 0 && (
        <section className="mt-10 max-w-[80ch] text-[13px]" data-testid="report-next-steps">
          <h2 className="text-[15px] font-semibold text-fg">What to do next</h2>
          <ul className="mt-2 list-disc space-y-1 pl-5">
            {(report.next_steps ?? []).map((t, i) => (
              <li key={i}>{t}</li>
            ))}
          </ul>
        </section>
      )}

      {report.notes.length > 0 && (
        <section className="mt-10 max-w-[80ch] border-t border-border pt-4 text-[12.5px] leading-relaxed" data-testid="report-notes">
          <h2 className="text-[13px] font-semibold text-fg">Notes</h2>
          <div className="mt-2 space-y-1 text-muted">
            {report.notes.map((n, i) =>
              n.heading ? (
                <h3 key={i} className="pt-2 font-semibold text-fg">
                  {n.text}
                </h3>
              ) : (
                <p key={i}>{n.text}</p>
              ),
            )}
          </div>
        </section>
      )}

      {report.sources.length > 0 && (
        <details className="mt-10 border-t border-border pt-3 text-[12px]" data-testid="report-sources">
          <summary className="cursor-pointer text-muted hover:text-fg">Where the numbers come from ({report.sources.length})</summary>
          <ol className="mt-2 space-y-2">
            {report.sources.map((s, i) => (
              <li key={i}>
                <span className="font-medium text-fg">{s.item}</span>
                <span className="text-muted">
                  {s.records ? ` · ${s.records} rows` : ""}
                  {s.as_of ? ` · as of ${shownCell(s.as_of, { type: "date" })}` : ""}
                  {s.measure ? ` · ${s.measure}` : ""}
                </span>
                {s.statement ? <pre className="mt-1 whitespace-pre-wrap break-words font-mono text-[11px] text-muted">{s.statement}</pre> : null}
              </li>
            ))}
          </ol>
        </details>
      )}
    </article>
  );
}

/** A designed report: the server's page in a frame of its own (its styles never meet the
 *  app's; no script runs in it; its own content policy), as tall as its content, printed on
 *  its own as the PDF. */
export function DesignedReport({ report }: { report: InstructReport }) {
  const frame = useRef<HTMLIFrameElement>(null);
  const [height, setHeight] = useState(900);
  // the same report as each kind of file (one layout drawn each way); the file Ask made first
  const formats = (
    [
      ["PowerPoint", report.deck_url],
      ["PDF", report.pdf_url],
      ["Word", report.word_url],
      ["Excel, every table", report.workbook_url],
    ] as [string, string | null | undefined][]
  )
    .map(([label, href]) => [label, safeHref(href ?? "")] as [string, string | null])
    .filter((x): x is [string, string] => Boolean(x[1]));
  useEffect(() => {
    const el = frame.current;
    if (!el) return;
    let seen: ResizeObserver | null = null;
    const fit = () => {
      const doc = el.contentDocument;
      if (doc?.documentElement) setHeight(doc.documentElement.scrollHeight);
    };
    const onLoad = () => {
      fit();
      const body = el.contentDocument?.body;
      if (body && typeof ResizeObserver !== "undefined") {
        seen = new ResizeObserver(fit);
        seen.observe(body);
      }
    };
    el.addEventListener("load", onLoad);
    return () => {
      el.removeEventListener("load", onLoad);
      seen?.disconnect();
    };
  }, [report.page_url]);
  return (
    <div className="mx-auto max-w-[1180px] print:hidden" data-testid="report-designed">
      <div className="flex flex-wrap items-baseline justify-end gap-x-5 gap-y-1 py-3 pl-16 pr-6 text-[12.5px] text-muted sm:pl-6">
        <span>Download</span>
        {formats.map(([label, href]) => (
          <a key={label} href={href} className="underline underline-offset-2 hover:text-fg">
            {label}
          </a>
        ))}
        <button type="button" onClick={() => frame.current?.contentWindow?.print()} className="underline underline-offset-2 hover:text-fg">
          Print
        </button>
      </div>
      {/* the page as paper: A4 wide, centred, with room round it; the page's own margins
          are inside it (the server's paper CSS), as it prints */}
      <div className="px-3 pb-10 sm:px-6" data-testid="report-desk">
        <div
          className="mx-auto w-full max-w-[210mm] border border-border bg-white shadow-[0_1px_3px_rgba(0,0,0,0.08)]"
          data-testid="report-paper"
        >
          <iframe
            ref={frame}
            title={report.title || report.name}
            src={safeHref(report.page_url ?? "") ?? undefined}
            sandbox="allow-same-origin allow-modals allow-popups allow-popups-to-escape-sandbox"
            className="block w-full border-0"
            style={{ height }}
          />
        </div>
      </div>
    </div>
  );
}

/** The report page of one made file, read through the file's own door. */
export function ReportPage({ fileId }: { fileId: string }) {
  const [report, setReport] = useState<InstructReport | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    const ctrl = new AbortController();
    setReport(null);
    setError(null);
    getInstructReport(fileId, ctrl.signal)
      .then((r) => !ctrl.signal.aborted && setReport(r))
      .catch((e) => !ctrl.signal.aborted && setError(plainError(e)));
    return () => ctrl.abort();
  }, [fileId]);
  if (error) return <p className="mx-auto max-w-[1100px] px-6 py-8 text-[13px] text-muted">{error}</p>;
  if (!report) return <p className="mx-auto max-w-[1100px] px-6 py-8 text-[13px] text-muted">Loading the report</p>;
  return report.page_url ? <DesignedReport report={report} /> : <ReportView report={report} />;
}
