"use client";

// How an answer's read rows and its proof read to a person: column names as words ("PO number",
// not PO_NUMBER), dates as dates, record numbers that open the record, and the check's working
// grouped under the query it came from instead of the same statement repeated on every line.
import { ChevronRight } from "@/lib/icons";
import { useSyncExternalStore, type ReactNode } from "react";
import { onViewingAs, viewingAs } from "@/lib/view-as";

const ACRONYM = new Set(["po", "pos", "so", "id", "qc", "sku", "uom", "cad", "usd", "eur", "eta", "bc", "mo", "gl", "ap", "ar", "url", "sql", "fm", "coa", "lc", "qa"]);

/** A raw column or table name ("po_number", "PO_NUMBER", "total") as a label ("PO number", "Total"); a label already written for people is kept. */
export function colLabel(h: string): string {
  const s = (h ?? "").trim();
  if (!s || !/^[A-Za-z0-9_]+$/.test(s)) return s;
  if (/^(?:n|cnt|count)$/i.test(s)) return "Count";
  const raw = s.includes("_") || s === s.toLowerCase() || s === s.toUpperCase();
  if (!raw) return s;
  const words = s.toLowerCase().split(/_+/).filter(Boolean);
  const label = words.map((w, i) => (ACRONYM.has(w) ? (w === "pos" ? "POs" : w.toUpperCase()) : i === 0 ? w[0].toUpperCase() + w.slice(1) : w)).join(" ");
  return label.replace(/^Vendor (name|number|code)$/i, "Supplier $1");
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const ISO = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$/;
const UUID_VALUE_RE = /^\{?[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\}?$/i;
const HIDDEN_COL_RE = /^(?:handle|record_handle|source_handle|unread_cells|row_id|object_id|_id|uuid|guid)$/i;
const HIDDEN_COL_SUFFIX_RE = /(?:^|_)(?:handle|unread_cells|uuid|guid)$/i;
const MONEY_COL_RE = /(?:amount|total|revenue|sales|spend|cost|value|price|balance|subtotal|invoiced|margin|owed|net|gross|cad|usd|eur|gbp)/i;
const COUNT_OR_RATE_COL_RE = /(?:count|qty|quantity|pct|percent|rate|days|orders|lines|rows|items|units|score|rank|index|year|month)/i;
const MONTH_COL_RE = /(?:^|_)(?:month|period|year_month|billing_month)(?:$|_)/i;
const PLAIN_NUMBER_RE = /^-?\d+(?:\.\d+)?$/;

/** True when a column holds internal plumbing (UUID handles, unread_cells) that should not clutter tables or cards. */
export function isHiddenColumn(
  col: string,
  rows?: readonly (string | number | null | undefined)[][],
  colIdx?: number,
): boolean {
  const c = (col ?? "").trim();
  if (!c) return false;
  if (HIDDEN_COL_RE.test(c) || HIDDEN_COL_SUFFIX_RE.test(c)) return true;
  if (rows && colIdx !== undefined && rows.length > 0) {
    const filled = rows
      .map((r) => String(r[colIdx] ?? "").trim())
      .filter(Boolean);
    if (filled.length > 0 && filled.every((v) => UUID_VALUE_RE.test(v))) return true;
  }
  return false;
}

/** True when every non-empty ISO date in a column is the 1st of a month (monthly series). */
export function isMonthStartColumn(
  col: string,
  rows: readonly (string | number | null | undefined)[][],
  colIdx: number,
): boolean {
  const filled = rows.map((r) => String(r[colIdx] ?? "").trim()).filter(Boolean);
  if (filled.length === 0) return false;
  const allFirst = filled.every((v) => /^\d{4}-\d{2}-01(?:[T ]00:00(?::00)?)?(?:Z|[+-]00:?00)?$/.test(v));
  return allFirst && (MONTH_COL_RE.test(col.trim()) || filled.length >= 2);
}

/** A cell as read from a record: an ISO date reads "28 Mar 2026" (a date-only value is never shifted by time zone); anything else is kept. */
export function cellText(v: string | null | undefined): string {
  const s = (v ?? "").trim();
  const m = ISO.exec(s);
  if (!m) return s;
  const [, y, mo, d, hh, mm, zone] = m;
  const month = MONTHS[Number(mo) - 1];
  if (!month) return s;
  if (!hh) return `${Number(d)} ${month} ${y}`;
  if (zone) {
    const t = new Date(s);
    if (!Number.isNaN(t.getTime())) {
      return t.toLocaleString("en-US", { day: "numeric", month: "short", year: "numeric", hour: "numeric", minute: "2-digit", timeZone: "America/Toronto" }).replace(/^(\w+) (\d+), (\d+),/, "$2 $1 $3,");
    }
  }
  return `${Number(d)} ${month} ${y}, ${hh}:${mm}`;
}

/** Format a table/card cell cleanly for people: month labels ("Jan 2026"), thousands separators ("522,285.50", "1,276"), preserving IDs and years. */
export function formatCellValue(
  raw: string | number | null | undefined,
  colName?: string,
  opts?: { monthStart?: boolean; monthOnly?: boolean },
): string {
  if (raw === null || raw === undefined) return "";
  const s = String(raw).trim();
  if (!s) return "";
  const iso = ISO.exec(s);
  if (iso) {
    const [, y, mo, d] = iso;
    const month = MONTHS[Number(mo) - 1];
    if (month && Number(d) === 1 && (opts?.monthStart || opts?.monthOnly || (colName && MONTH_COL_RE.test(colName.trim())))) {
      return `${month} ${y}`;
    }
    return cellText(s);
  }
  const col = (colName ?? "").trim();
  if (col && (isIdColumn(col) || isNonMetricColumn(col))) return s;
  if (PLAIN_NUMBER_RE.test(s)) {
    const n = Number(s);
    if (!Number.isFinite(n)) return s;
    // Never add commas to 4-digit calendar years (1990..2099)
    if (/^(?:19|20)\d{2}$/.test(s) && (!col || /year|yr/i.test(col))) return s;
    const isMoney = Boolean(col && MONEY_COL_RE.test(col) && !COUNT_OR_RATE_COL_RE.test(col));
    const hasDecimal = s.includes(".");
    if (isMoney || hasDecimal) {
      const decLen = hasDecimal ? Math.min(2, Math.max(2, s.split(".")[1]?.length ?? 2)) : 2;
      return n.toLocaleString("en-US", {
        minimumFractionDigits: isMoney ? 2 : hasDecimal ? 2 : 0,
        maximumFractionDigits: isMoney ? 2 : decLen,
      });
    }
    if (Math.abs(n) >= 1000) {
      return n.toLocaleString("en-US");
    }
  }
  return cellText(s);
}

const BARE_AMOUNT = /^(-?)(\d+)(\.\d+)?$/;
const strip = (c: string | null | undefined) => (c ?? "").replace(/\*\*/g, "").trim();

/**
 * Which columns of a table the answer wrote hold amounts, decided from the values alone: a column is
 * an amount column when most of its filled cells are bare decimals with 2+ decimal places
 * (1168912.90) and every other filled cell is a bare number or a placeholder. Identifier columns
 * (PO5482, 106001, 2026) carry no decimals, so they never qualify; a header that names record
 * numbers rules a column out as well.
 */
export function amountColumns(head: string[], rows: (string | null)[][]): boolean[] {
  return head.map((h, j) => {
    const cleanHead = h.replace(/\*\*/g, "");
    if (isIdColumn(cleanHead) || isNonMetricColumn(cleanHead)) return false;
    const cells = rows.map((r) => strip(r[j])).filter((c) => c !== "" && !/^(?:[-–]|n\/a)$/i.test(c));
    if (cells.length === 0) return false;
    const decimals = cells.filter((c) => /^-?\d+\.\d{2,}$/.test(c)).length;
    return decimals * 2 > cells.length && cells.every((c) => BARE_AMOUNT.test(c));
  });
}

/** A bare number in an amount column shown grouped ("1168912.90" -> "1,168,912.90"), decimals as given; bold markers are kept. */
export function groupAmountCell(text: string): string {
  const m = /^(\s*(?:\*\*)?)(-?)(\d+)(\.\d+)?((?:\*\*)?\s*)$/.exec(text);
  if (!m) return text;
  const [, pre, sign, int, dec, post] = m;
  return `${pre}${sign}${int.replace(/\B(?=(\d{3})+(?!\d))/g, ",")}${dec ?? ""}${post}`;
}

const FOCUS_PREFIX_RE = /^Focus\s+on\s+([A-Za-z][A-Za-z &/-]{1,36}?)(?:\s*\([^)]{0,160}\))?\s*:\s*/i;

/** Strip leaked internal Genie Space focus-mode prefixes ("Focus on Purchasing (...): ...") from saved questions or activity titles. */
export function stripFocusPrefix(raw: string): { space: string | null; text: string } {
  const trimmed = (raw ?? "").trim();
  const m = FOCUS_PREFIX_RE.exec(trimmed);
  if (!m) return { space: null, text: trimmed };
  const rest = trimmed.slice(m[0].length).trim();
  return { space: m[1].trim(), text: rest || trimmed };
}

const ID_HEAD = /^(?:(?:po|purchase order|sales order|so|ao|assembly order|order|batch|lot|invoice|supplier invoice|sales invoice|quote|shipment|receipt|mo|manufacturing order|item|product|sku)(?: (?:number|no\.?|#|id|code))?|(?:po|so|ao|order|batch|lot|invoice|quote) ?#)$/i;
const ID_CELL = /^[A-Z]{0,5}[- ]?\d{3,}[A-Z0-9-]*$/i;

const EXPLICIT_CODE_ID_TOKENS = new Set([
  "id",
  "no",
  "num",
  "number",
  "code",
  "ref",
  "bol",
  "tracking",
  "phone",
  "zip",
  "postal",
  "year",
]);

const ENTITY_NOUN_ID_TOKENS = new Set([
  "invoice",
  "inv",
  "po",
  "so",
  "sku",
  "lot",
  "batch",
  "doc",
  "document",
  "account",
]);

const EXPLICIT_METRIC_TOKENS = new Set([
  "amount",
  "total",
  "balance",
  "sum",
  "count",
  "qty",
  "quantity",
  "usd",
  "cad",
  "eur",
  "gbp",
  "price",
  "cost",
  "value",
  "revenue",
  "spend",
  "margin",
  "pct",
  "percent",
  "days",
  "age",
  "rate",
  "subtotal",
  "net",
  "gross",
  "owed",
  "paid",
  "tax",
  "units",
  "lines",
  "items",
  "change",
]);

const RECORD_ID_TOKENS = new Set([
  "po",
  "so",
  "ao",
  "mo",
  "sku",
  "lot",
  "batch",
  "invoice",
  "inv",
  "doc",
  "document",
  "bol",
  "quote",
  "shipment",
  "receipt",
]);

const DATE_COL_TOKENS = new Set([
  "date",
  "due",
  "eta",
  "time",
  "created",
  "updated",
  "promised",
  "expected",
  "posted",
  "month",
  "period",
]);

const NON_ID_DESCRIPTOR_TOKENS = new Set([
  "status",
  "type",
  "name",
  "notes",
  "note",
  "description",
  "desc",
  "reason",
  "comment",
  "comments",
  "currency",
  "method",
  "terms",
  "address",
  "email",
]);

function cleanHeaderLabel(label: string): string {
  return (label ?? "").replace(/\*\*|__|`/g, "").trim();
}

function headerTokens(label: string): string[] {
  const clean = cleanHeaderLabel(label);
  if (!clean) return [];
  const normalized = colLabel(clean)
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1 $2")
    .replace(/([a-z])([A-Z])/g, "$1 $2")
    .toLowerCase();
  return normalized.match(/[a-z]+/g) ?? [];
}

/** True when a column header explicitly names a numeric metric or monetary amount. */
export function isExplicitMetricColumn(label: string): boolean {
  const clean = cleanHeaderLabel(label);
  if (!clean) return false;
  if (/[%$€£]/.test(clean)) return true;
  return headerTokens(clean).some((t) => EXPLICIT_METRIC_TOKENS.has(t));
}

/** True when a column holds identifiers/codes/numbers that must never be plotted as a metric or comma-grouped. */
export function isNonMetricColumn(label: string): boolean {
  const clean = cleanHeaderLabel(label);
  if (!clean) return false;
  if (isExplicitMetricColumn(clean)) return false;
  const tokens = headerTokens(clean);
  if (tokens.some((t) => EXPLICIT_CODE_ID_TOKENS.has(t))) return true;
  if (/[a-z0-9]\s*#$/i.test(clean)) return true;
  if (tokens.some((t) => DATE_COL_TOKENS.has(t) || NON_ID_DESCRIPTOR_TOKENS.has(t))) return false;
  if (ID_HEAD.test(colLabel(clean).trim())) return true;
  if (tokens.some((t) => ENTITY_NOUN_ID_TOKENS.has(t))) return true;
  return false;
}

/** True when a column holds record numbers a person would open (PO number, Batch, Invoice...). */
export function isIdColumn(label: string): boolean {
  const clean = cleanHeaderLabel(label);
  if (!clean) return false;
  if (isExplicitMetricColumn(clean)) return false;
  if (ID_HEAD.test(colLabel(clean).trim())) return true;
  const tokens = headerTokens(clean);
  if (tokens.some((t) => DATE_COL_TOKENS.has(t) || NON_ID_DESCRIPTOR_TOKENS.has(t))) return false;
  return tokens.some((t) => RECORD_ID_TOKENS.has(t));
}

/** Asks the app around the page to open the record with this number (the Workbench shell listens; elsewhere it is plain text). */
export function openRecordByNumber(q: string, kind?: string) {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("workbench:open-record", { detail: { q, kind } }));
}

/** True for a value shaped like a record number (106001, PO100109, BC-12345). */
export const isRecordNumber = (v: string) => ID_CELL.test(v.replace(/\*\*/g, "").trim());

// Numbers the shell looked up and found no record for: shown as plain text from then on, so a
// number is never a link that leads nowhere (owner 12-09: "No internal record matched" chips).
const unmatched = new Set<string>();
const unmatchedListeners = new Set<() => void>();
let unmatchedVersion = 0;
// per reader: a number another person (view-as) could not open may still open as you
const unmatchedKey = (q: string) => `${viewingAs()?.key ?? "self"}|${q.replace(/\*\*/g, "").trim().toLowerCase()}`;

/** The shell found no record for ``q``: every link on that number becomes plain text. */
export function markUnmatched(q: string) {
  const k = unmatchedKey(q);
  if (!q.trim() || unmatched.has(k)) return;
  unmatched.add(k);
  unmatchedVersion += 1;
  for (const l of unmatchedListeners) l();
}

/** True when the shell already looked ``q`` up and found no record. */
export function isUnmatched(q: string): boolean {
  return unmatched.has(unmatchedKey(q));
}

/** Re-render when a number is found to match no record (read with ``isUnmatched``). */
export function useUnmatchedVersion(): number {
  return useSyncExternalStore(
    (l) => {
      unmatchedListeners.add(l);
      // switching who the app reads as changes which numbers are plain
      const off = onViewingAs(() => {
        unmatchedVersion += 1;
        l();
      });
      return () => {
        unmatchedListeners.delete(l);
        off();
      };
    },
    () => unmatchedVersion,
    () => 0,
  );
}

/** A record number in text: a link that opens the record, or plain text once the shell found none. */
export function RecordChip({ value, kind, className = "rec-link" }: { value: string; kind: string; className?: string }): ReactNode {
  useUnmatchedVersion();
  if (isUnmatched(value)) return value;
  return (
    <button type="button" className={className} title={`Open ${kind} ${value}`} onClick={() => openRecordByNumber(value, kind)}>
      {value}
    </button>
  );
}

/** A record number in a table: opens the record beside the answer. */
export function RecordCell({ value, kind }: { value: string; kind: string }): ReactNode {
  const v = value.trim();
  if (!ID_CELL.test(v)) return value;
  return <RecordChip value={v} kind={kind} />;
}

// ---- the check's working, grouped under its query ----

type Fact = { row?: number; col?: string; agg?: string; currency?: string; expr?: string; value: string; raw: string };
type Group = { sql: string; facts: Fact[] };

const LINE = /^([\s\S]+?) = ([\s\S]*?), from the statement ([\s\S]+)$/;
const ROW_FACT = /^sql:\/\/\w+#row=(\d+)\.(\w+)$/;
const AGG_FACT = /^(count|sum|avg|min|max)\(sql:\/\/\w+(?:\.(\w+))?(?:,\s*([A-Z]{3}))?\)$/i;

/**
 * Humanize compound `sql://<hash>#row=N.col` formulas and strip trailing `| N` rounding markers
 * so Proof never dumps raw internal SQL URIs onto the page.
 */
export function humanizeProofFormula(rawExpr: string): { label: string; isPureSum: boolean } {
  const stripped = rawExpr.replace(/\s*\|\s*\d+\s*$/, "").trim();
  // Pure "+" sum of sql://<hash>#row=N.col references on the same column -> "Sum of rows 1–4 (amount due)"
  const addParts = stripped.split(/\s*\+\s*/);
  if (addParts.length >= 2 && addParts.every((p) => ROW_FACT.test(p.trim()))) {
    const parsed = addParts.map((p) => {
      const m = ROW_FACT.exec(p.trim())!;
      return { row: Number(m[1]) + 1, col: m[2] };
    });
    const firstCol = parsed[0].col.toLowerCase();
    if (parsed.every((p) => p.col.toLowerCase() === firstCol)) {
      const rows = [...new Set(parsed.map((p) => p.row))].sort((a, b) => a - b);
      const contiguous = rows.length >= 2 && rows[rows.length - 1] - rows[0] === rows.length - 1;
      const rowSpan = contiguous
        ? `rows ${rows[0]}\u2013${rows[rows.length - 1]}`
        : rows.length <= 6
          ? `rows ${rows.join(", ")}`
          : `${rows.length} rows`;
      return {
        label: `Sum of ${rowSpan} (${colLabel(parsed[0].col).toLowerCase()})`,
        isPureSum: true,
      };
    }
  }
  const replaced = stripped
    .replace(/sql:\/\/\w+#row=(\d+)\.(\w+)/g, (_m, n: string, col: string) => `Row ${Number(n) + 1} ${colLabel(col).toLowerCase()}`)
    .replace(/sql:\/\/\w+\.(\w+)/g, (_m, col: string) => colLabel(col).toLowerCase())
    .replace(/sql:\/\/\w+/g, "query result")
    .replace(/\s+/g, " ")
    .trim();
  return { label: replaced, isPureSum: false };
}

/** Humanize a standalone fallback line in `Proof` (`other`) if it contains `sql://` references or `| N` rounding markers. */
export function humanizeProofOtherLine(line: string): string {
  const trimmed = line.trim();
  if (!/sql:\/\/|\s\|\s*\d+\s*(?:=|$)/.test(trimmed)) return line;
  const eq = /^([\s\S]+)\s+=\s+([\s\S]+)$/.exec(trimmed);
  if (eq) {
    const h = humanizeProofFormula(eq[1]);
    const rhs = eq[2].replace(/\s*\|\s*\d+\s*$/, "").trim();
    return h.isPureSum ? `${h.label}: ${rhs}` : `${h.label} = ${rhs}`;
  }
  return humanizeProofFormula(trimmed).label;
}

/** The check's working lines grouped by the statement they came from; lines in another shape are returned as they are. */
export function groupWorking(lines: string[]): { groups: Group[]; other: string[] } {
  const groups: Group[] = [];
  const other: string[] = [];
  for (const line of lines) {
    const m = LINE.exec(line.trim());
    if (!m) { other.push(line); continue; }
    const [, expr, value, sql] = m;
    let g = groups.find((x) => x.sql === sql.trim());
    if (!g) { g = { sql: sql.trim(), facts: [] }; groups.push(g); }
    const r = ROW_FACT.exec(expr.trim());
    const a = AGG_FACT.exec(expr.trim());
    if (r) g.facts.push({ row: Number(r[1]), col: r[2], value, raw: line });
    else if (a) g.facts.push({ agg: a[1].toLowerCase(), col: a[2], currency: a[3], value, raw: line });
    else g.facts.push({ expr: expr.trim(), value, raw: `${expr} = ${value}` });
  }
  return { groups, other };
}

/** What a statement read, in words: the table, its filter, its grouping. */
export function describeStatement(sql: string): { table: string; where: string | null; by: string | null } {
  const from = /\bFROM\s+([\w."]+)/i.exec(sql)?.[1]?.replace(/"/g, "").split(".").pop() ?? "";
  const whereRaw = /\bWHERE\s+([\s\S]+?)(?=\s+(?:GROUP BY|ORDER BY|LIMIT|HAVING)\b|$)/i.exec(sql)?.[1]?.trim() ?? null;
  const byRaw = /\bGROUP BY\s+([\s\S]+?)(?=\s+(?:ORDER BY|LIMIT|HAVING)\b|$)/i.exec(sql)?.[1]?.trim() ?? null;
  const words = (t: string) => t.replace(/\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/g, (w) => colLabel(w).toLowerCase().replace(/\bpo\b/g, "PO"));
  const where = whereRaw
    ? words(whereRaw).replace(/(\b[\w ]+?) = '([^']*)'/g, "$1 is $2").replace(/\bAND\b/g, "and").replace(/\bOR\b/g, "or").replace(/\bIS NOT NULL\b/g, "is set").replace(/\bIS NULL\b/g, "is empty")
    : null;
  const by = byRaw ? byRaw.split(",").map((s) => colLabel(s.trim()).toLowerCase()).join(", ") : null;
  return { table: from ? colLabel(from) : "Query", where, by };
}

const AGG_WORD: Record<string, string> = { count: "Rows found", sum: "Sum of", avg: "Average", min: "Lowest", max: "Highest" };

/** The answer's working, one block per query: what it read, the figures taken from each row, the totals, and the SQL on demand. */
export function Proof({ lines, testId }: { lines: string[]; testId?: string }) {
  const { groups, other } = groupWorking(lines);
  if (groups.length === 0 && other.length === 0) return null;
  return (
    <div className="proof" data-testid={testId}>
      {groups.map((g, i) => {
        const d = describeStatement(g.sql);
        const rows = new Map<number, Fact[]>();
        for (const f of g.facts) if (f.row != null) rows.set(f.row, [...(rows.get(f.row) ?? []), f]);
        const aggs = g.facts.filter((f) => f.agg);
        const loose = g.facts.filter((f) => f.row == null && !f.agg);
        return (
          <section key={i} className="proof-group">
            <p className="proof-head">
              <b>{d.table}</b>
              {/* the filter is SQL ("r.supplier ILIKE '%croda%'", "(NOT (pilot))"): it stays in the SQL below */}
              {d.by && <span>, by {d.by}</span>}
            </p>
            <dl className="proof-facts">
              {aggs.filter((f) => f.agg === "count").map((f, j) => (
                <div key={`c${j}`}><dt>{AGG_WORD.count}</dt><dd className="num">{f.value}</dd></div>
              ))}
              {[...rows.entries()].sort((a, b) => a[0] - b[0]).map(([r, fs]) => (
                <div key={`r${r}`}>
                  <dt>Row {r + 1}</dt>
                  <dd>{fs.map((f, j) => <span key={j} className="proof-pair"><span>{colLabel(f.col ?? "")}</span> <b className="num">{f.value}</b></span>)}</dd>
                </div>
              ))}
              {aggs.filter((f) => f.agg !== "count").map((f, j) => (
                <div key={`a${j}`}>
                  <dt>{AGG_WORD[f.agg ?? ""] ?? f.agg} {colLabel(f.col ?? "").toLowerCase()}{f.currency ? `, ${f.currency}` : ""}</dt>
                  <dd className="num"><b>{f.value}</b></dd>
                </div>
              ))}
              {loose.map((f, j) => {
                const rawExpr = f.expr ?? "";
                if (rawExpr && (/sql:\/\//.test(rawExpr) || /\s*\|\s*\d+\s*$/.test(rawExpr))) {
                  const h = humanizeProofFormula(rawExpr);
                  if (h.isPureSum) {
                    return (
                      <div key={`l${j}`}>
                        <dt>{h.label}</dt>
                        <dd className="num"><b>{f.value}</b></dd>
                      </div>
                    );
                  }
                  return (
                    <div key={`l${j}`}>
                      <dt>Calculated</dt>
                      <dd>{h.label} = <b className="num">{f.value}</b></dd>
                    </div>
                  );
                }
                return <div key={`l${j}`}><dt>Figure</dt><dd>{f.raw}</dd></div>;
              })}
            </dl>
          </section>
        );
      })}
      {other.length > 0 && (
        <ul className="proof-other">
          {other.map((w, i) => <li key={`${i}-${w}`}>{humanizeProofOtherLine(w)}</li>)}
        </ul>
      )}
    </div>
  );
}

// ---- a chart from an answer's own rows (Genie parity) ----

const NUMERIC = /^-?[$€£]?\s?-?\d[\d,]*(\.\d+)?%?$/;
const SKIP_COL = /(^|_)(id|code|number|no|row_count|unread_cells|rows|handle)$/i;
const DATE = /^\d{4}-\d{2}(-\d{2})?([T ].*)?$/;

/** When an answer's rows are a time series (dates against figures) or a comparison (a handful of
 *  names against figures) and the answer brought no chart, the chart those rows make; else null. */
export function chartFromRows(
  columns: string[], rows: (string | null)[][], opts: { sql?: string | null; asOf?: string | null; title?: string } = {},
): import("./answer-chart").AskChart | null {
  if (!columns.length || rows.length < 2 || rows.length > 60) return null;
  const val = (r: (string | null)[], j: number) => String(r[j] ?? "").trim();
  const isNum = (j: number) =>
    !SKIP_COL.test(columns[j]) &&
    !isIdColumn(columns[j]) &&
    !isNonMetricColumn(columns[j]) &&
    rows.every((r) => val(r, j) === "" || NUMERIC.test(val(r, j))) &&
    rows.some((r) => val(r, j) !== "");
  const dateCol = columns.findIndex((_, j) => rows.every((r) => DATE.test(val(r, j))));
  const textCol = columns.findIndex((_, j) => !isNum(j) && rows.every((r) => val(r, j) !== "") && new Set(rows.map((r) => val(r, j))).size === rows.length);
  const label = dateCol >= 0 ? dateCol : textCol;
  if (label < 0) return null;
  // a series over time needs at least three points; a comparison at most two dozen names
  if (dateCol >= 0 ? rows.length < 3 : rows.length > 24) return null;
  // one measure, one axis: the money or count the rows are about (never two units on one scale)
  const numCols = columns.map((_, j) => j).filter((j) => j !== label && isNum(j));
  const pref = numCols.find((j) => /(total|amount|revenue|value|sales|spend|cost|invoiced|count|orders|quantity)/i.test(columns[j])) ?? numCols[0];
  const nums = pref === undefined ? [] : [pref];
  if (!nums.length) return null;
  const curCol = columns.findIndex((c) => /(^|_)currency$/i.test(c));
  const curs = curCol >= 0 ? [...new Set(rows.map((r) => val(r, curCol)).filter(Boolean))] : [];
  if (curs.length > 1) return null; // two currencies never share one axis
  const ordered = dateCol >= 0 ? [...rows].sort((a, b) => val(a, label).localeCompare(val(b, label))) : rows;
  const toNum = (s: string) => { const n = Number(s.replace(/[$€£,%\s]/g, "")); return Number.isFinite(n) ? n : null; };
  const series = nums.map((j) => ({ name: colLabel(columns[j]), values: ordered.map((r) => toNum(val(r, j))) }));
  return {
    kind: dateCol >= 0 ? "line" : "bar",
    title: opts.title || `${series.map((s) => s.name).join(" and ")} by ${colLabel(columns[label]).toLowerCase()}`,
    labels: ordered.map((r) => val(r, label)),
    series,
    currency: curs[0] ?? null,
    sql: opts.sql ?? null,
    as_of: opts.asOf ?? null,
  } as import("./answer-chart").AskChart;
}
