"use client";

// A figure an answer cites that is a calculation over the records (a sql:// source): how it
// was worked out in words, the result, and the records behind it, each opening as its own
// source (and in its own system where one is linked). The statement itself is shown to
// Advanced readers only, as Insights does.

import Link from "next/link";
import { useState } from "react";
import { useAuth } from "@/components/auth";
import { isOpsReader } from "@/components/shell-access";
import { getSource } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { isSavedRowHandle } from "@/lib/saved-row";
import { formatDateTime, safeHref } from "@/lib/format";
import { colLabel, formatCellValue } from "./answer-format";
import type { SourceView } from "@/lib/types";
import { ErrorNotice } from "./ui/notice";

type Query = NonNullable<SourceView["query"]>;
type QueryRecord = NonNullable<Query["records"]>[number];

/** "staff" (what was read, in words) as a heading: "Staff". */
const sentenceCase = (s: string) => (/^[a-z]/.test(s) ? s[0].toUpperCase() + s.slice(1) : s);

const counted = (n: number, word: string) => `${n.toLocaleString()} ${word}${n === 1 ? "" : "s"}`;

const HIDDEN = new Set(["handle", "cite", "row_count", "unread_cells"]);

/** A cell as people read it: no control characters, yes/no for a flag, dates as "5 Dec 2026",
 * numbers grouped, money with the currency its row holds for it (``<column>_currency``). */
export function shownCell(raw: string | null | undefined, column: string, row: readonly (string | null | undefined)[], columns: readonly string[]): string {
  const s = String(raw ?? "").replace(/[\u0000-\u001f\u007f]/g, "").trim();
  if (!s) return "";
  const flag = s.toLowerCase();
  if (flag === "true" || flag === "t") return "Yes";
  if (flag === "false" || flag === "f") return "No";
  const shown = formatCellValue(s, column);
  const at = columns.indexOf(`${column}_currency`);
  const ccy = at >= 0 ? String(row[at] ?? "").trim() : "";
  return ccy && /^-?[\d,]+(?:\.\d+)?$/.test(shown) ? `${shown} ${ccy}` : shown;
}

/** A currency column beside its amount says nothing on its own: shown with the amount. */
const currencyOf = (name: string, columns: readonly string[]) => name.endsWith("_currency") && columns.includes(name.slice(0, -"_currency".length));

/** Pure: the columns of a result a reader is shown (handles and bookkeeping left out), with
 * their positions in the row. */
export function shownColumns(columns: readonly string[]): { name: string; at: number }[] {
  return columns.map((name, at) => ({ name, at })).filter((c) => !HIDDEN.has(c.name) && !c.name.endsWith("_handle") && !currencyOf(c.name, columns));
}

/** One verified row has no aggregate, formula or inferred record history. */
export function SavedRowFields({ query }: { query: Query }) {
  const cols = shownColumns(query.columns);
  const row = query.rows[0];
  if (!cols.length || query.rows.length !== 1 || !row || row.length !== query.columns.length) {
    return <p role="status">The saved row isn’t available.</p>;
  }
  return (
    <div className="mt-5 text-[16px] leading-6 text-fg" data-testid="saved-row-fields">
      <dl className="border-y border-border">
        {cols.map((c) => (
          <div key={c.at} className="grid gap-1 border-b border-border py-3 last:border-b-0 sm:grid-cols-[minmax(10rem,35%)_1fr] sm:gap-5">
            <dt className="[overflow-wrap:anywhere]">{colLabel(c.name)}</dt>
            <dd className="font-medium tabular-nums [overflow-wrap:anywhere]">
              {shownCell(row[c.at], c.name, row, query.columns) || <span aria-label="Empty">—</span>}
            </dd>
          </div>
        ))}
      </dl>
      <p className="mt-5 text-[15px] leading-6">Saved with the answer on {formatDateTime(query.answered_at)}</p>
      {query.rows_note && <p className="mt-1 text-[15px] leading-6">{query.rows_note}</p>}
    </div>
  );
}

export function QuerySource({ view, headingLevel = 1, titleId, below }: { view: SourceView; headingLevel?: 1 | 2; titleId?: string; below?: React.ReactNode }) {
  const q = view.query as Query;
  const { state } = useAuth();
  const advanced = state.status === "signed-in" && isOpsReader(state.me);
  // the records as first read: one per document when they are lines of documents (the lines
  // are one click away), else one per record
  const [shown, setShown] = useState<Query>(q);
  const [records, setRecords] = useState<QueryRecord[]>(q.records ?? []);
  const [next, setNext] = useState<number | null>(q.records_next ?? null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const H = headingLevel === 1 ? "h1" : "h2";
  const cols = shownColumns(q.columns);
  const recordCols = shown.records_columns ?? [];
  const byLine = shown.records_by_line === true;
  const group = shown.records_group ?? null;

  if (isSavedRowHandle(view.handle)) {
    return (
      <article className="mx-auto w-full max-w-[840px] px-5 pt-9 pb-10 sm:px-10" data-testid="query-source">
        <H id={titleId} className="text-[26px] font-semibold tracking-[-0.02em] text-fg">{q.about}</H>
        <SavedRowFields query={q} />
        {below}
      </article>
    );
  }

  async function more() {
    if (next === null) return;
    setLoading(true);
    setError(null);
    try {
      const page = await getSource(view.handle, next, undefined, false, byLine);
      setRecords((r) => [...r, ...(page.query?.records ?? [])]);
      setNext(page.query?.records_next ?? null);
    } catch (e) {
      setError(plainError(e));
    } finally {
      setLoading(false);
    }
  }

  /** Switch between one row per document and one row per line: the same records, read again. */
  async function switchTo(lines: boolean) {
    setLoading(true);
    setError(null);
    try {
      const page = await getSource(view.handle, 0, undefined, false, lines);
      if (page.query) {
        setShown(page.query);
        setRecords(page.query.records ?? []);
        setNext(page.query.records_next ?? null);
      }
    } catch (e) {
      setError(plainError(e));
    } finally {
      setLoading(false);
    }
  }

  const total = shown.records_total;
  const lineTotal = shown.records_lines;
  // the records of the result's rows the answer's figures came from, when the link says so
  const forRows = (shown.records_for ?? []).map((r) => r.replace(/_/g, " ")).filter(Boolean);
  const behind = forRows.length > 0 ? `Records behind ${forRows.join(" and ")}` : "Records behind it";
  const heading =
    total == null
      ? behind
      : group && !byLine && lineTotal != null
        ? `${behind} (${counted(total, group)}, ${counted(lineTotal, "line")})`
        : group
          ? `${behind} (${counted(total, "line")})`
          : `${behind} (${total.toLocaleString()})`;

  return (
    <article className="mx-auto w-full max-w-[760px] space-y-6 px-5 pt-9 pb-10 sm:px-10" data-testid="query-source">
      <header>
        <p className="text-[12px] text-muted">How this figure was worked out</p>
        <H id={titleId} className="mt-1 text-[20px] font-semibold tracking-[-0.015em] text-fg">
          {sentenceCase(q.about)}
        </H>
        <p className="mt-1 text-[12px] text-muted">Read for your answer on {formatDateTime(q.answered_at)}</p>
      </header>

      <section aria-label="How it was worked out" className="space-y-1.5 text-[13.5px] leading-6" data-testid="query-how">
        <p>
          <span className="text-muted">Read: </span>
          {sentenceCase(q.reads.join(", "))}
        </p>
        {q.conditions.length > 0 ? (
          <div>
            <p className="text-muted">Kept only where:</p>
            <ul className="ml-4 list-disc">
              {q.conditions.map((c, i) => (
                <li key={i}>{c}</li>
              ))}
            </ul>
          </div>
        ) : (
          <p className="text-muted">Every row was counted.</p>
        )}
        {(q.grouped_by ?? []).length > 0 && (
          <p>
            <span className="text-muted">Totals for each: </span>
            {(q.grouped_by ?? []).map((g) => colLabel(g.trim().replace(/\s+/g, "_"))).join(", ")}
          </p>
        )}
        {q.measure && (
          <p>
            <span className="text-muted">Agreed measure: </span>
            {q.measure}
          </p>
        )}
      </section>

      <section aria-label="Result" data-testid="query-result">
        <h3 className="text-[13px] font-semibold text-fg">Result</h3>
        {q.rows_note && <p className="mt-1 text-[12.5px] text-muted">{q.rows_note}</p>}
        <div className="mt-2 overflow-x-auto border-y border-border">
          <table className="w-full text-[14px]">
            <thead>
              <tr className="text-left text-muted">
                {cols.map((c) => (
                  <th key={c.at} className="px-2 py-1.5 font-medium">
                    {colLabel(c.name)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {q.rows.map((r, i) => (
                <tr key={i} className="border-t border-border/60">
                  {cols.map((c) => (
                    <td key={c.at} className="px-2 py-1.5 tabular-nums">
                      {/* a group the result totals with no value says so ("No department") */}
                      {(r[c.at] ?? "") === "" && c === cols[0] && (q.grouped_by ?? []).length > 0
                        ? <span className="text-muted">No {colLabel(c.name).toLowerCase()}</span>
                        : shownCell(r[c.at], c.name, r, q.columns)}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      <section aria-label="Records behind it" data-testid="query-records">
        <div className="flex flex-wrap items-baseline justify-between gap-x-3">
          <h3 className="text-[13px] font-semibold text-fg">{heading}</h3>
          {group && !q.records_note && (
            <button
              type="button"
              onClick={() => switchTo(!byLine)}
              disabled={loading}
              data-testid="query-records-mode"
              className="cursor-pointer text-[12.5px] text-accent hover:underline disabled:opacity-60"
            >
              {byLine ? `Group by ${group}` : "Show each line"}
            </button>
          )}
        </div>
        {q.records_note ? (
          <p className="mt-1 text-[12.5px] text-muted">{q.records_note}</p>
        ) : (
          <>
            <div className="mt-2 overflow-x-auto border-y border-border">
              <table className="w-full text-[14px]">
                <thead>
                  <tr className="text-left text-muted">
                    {recordCols.map((c) => currencyOf(c, recordCols) ? null : (
                      <th key={c} className="px-2 py-1.5 font-medium">
                        {colLabel(c)}
                      </th>
                    ))}
                    <th className="px-2 py-1.5 font-medium">
                      <span className="sr-only">Open</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {records.map((r) => {
                    const openHref = safeHref(r.open_url);
                    const extHref = safeHref(r.external_url);
                    return (
                      <tr key={r.handle} className="border-t border-border/60" data-testid="query-record">
                        {recordCols.map((c, i) => currencyOf(c, recordCols) ? null : (
                          <td key={c} className="px-2 py-1.5 tabular-nums">
                            {i === 0 ? (
                              openHref ? (
                                <Link href={openHref} className="text-accent hover:underline">
                                  {shownCell(r.cells[0] ?? r.label, c, r.cells, recordCols) || "(no number)"}
                                </Link>
                              ) : (
                                shownCell(r.cells[0] ?? r.label, c, r.cells, recordCols)
                              )
                            ) : (
                              shownCell(r.cells[i], c, r.cells, recordCols)
                            )}
                          </td>
                        ))}
                        <td className="px-2 py-1.5 whitespace-nowrap">
                          {extHref ? (
                            <a href={extHref} target="_blank" rel="noreferrer" className="text-accent hover:underline">
                              {r.external_label ?? "Open original"}
                            </a>
                          ) : null}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {next !== null && (
              <button
                type="button"
                onClick={more}
                disabled={loading}
                data-testid="query-records-more"
                className="mt-2 inline-flex h-8 cursor-pointer items-center rounded-md border border-border px-3 text-[12.5px] font-medium hover:bg-hover disabled:opacity-60"
              >
                {loading ? "Loading" : `Show the next ones (${records.length.toLocaleString()} of ${(total ?? 0).toLocaleString()} shown)`}
              </button>
            )}
            {error && <ErrorNotice className="mt-2" message={error} />}
          </>
        )}
      </section>

      {advanced && q.statement && (
        <details data-testid="query-sql">
          <summary className="cursor-pointer text-[12.5px] font-medium text-muted">The statement (SQL)</summary>
          <pre className="mt-2 overflow-x-auto rounded-md bg-surface-2 p-2 text-[11.5px] leading-4 whitespace-pre-wrap">{q.statement}</pre>
        </details>
      )}
      {below}
    </article>
  );
}
