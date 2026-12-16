"use client";

// A purchase order as a document: header facts, the lines table, then receipts and invoices.
// Everything is read from the order's business page (BizPage) and its lifecycle; a value the
// records do not hold is said as "Not on record", never filled in.
import Link from "next/link";
import { Cell } from "@/components/biz-cell";
import { formatDate, formatMoney, formatNumber, money, safeHref } from "@/lib/format";
import { LoadProblem } from "@/components/ui/notice";
import { dayLabel, type Custody } from "@/lib/custody";
import type { CitationValues, LifecycleCitation, LifecyclePo, LifecycleStep } from "@/lib/po-lifecycle";
import type { BizCell, BizPage } from "@/lib/types";

const NONE = "Not on record";
const SectionTitle = ({ children }: { children: React.ReactNode }) => <h2 className="mb-3 text-[18px] leading-6 font-semibold tracking-[-0.01em] text-fg">{children}</h2>;

function fact(door: BizPage, ...labels: string[]): BizCell | null {
  for (const l of labels) {
    const f = door.facts.find((x) => x.label === l || x.label.startsWith(`${l} `));
    if (f) return f.value;
  }
  return null;
}

const empty = (c: BizCell | null) => !c || (c.text == null && c.day == null && c.number == null && c.money == null && !c.hidden) || c.text === "No date on record";

function Field({ label, value, wide }: { label: string; value: BizCell | null; wide?: boolean }) {
  return (
    <div className={wide ? "col-span-2" : undefined}>
      <dt className="text-[14px] leading-5 text-muted">{label}</dt>
      <dd className="mt-0.5 text-[16px] leading-6 text-fg">
        {empty(value) ? <span className="text-muted">{NONE}</span> : <Cell c={value as BizCell} />}
      </dd>
    </div>
  );
}

const colRight = (c: string) => /^(Ordered|Received|Invoiced|Unit price|Line total)$/.test(c);
const hasAny = (rows: BizCell[][], i: number) => rows.some((r) => !empty(r[i] ?? null));

function LinesTable({ door }: { door: BizPage }) {
  const s = door.sections.find((x) => x.key === "lines" && x.rows.length > 0);
  if (!s) return <p className="text-[14px] text-muted">No lines on record for this order.</p>;
  // the spec's eight columns; "Expected" is a date the order page already shows in the header
  const want = ["Item", "Description", "Ordered", "Received", "Invoiced", "Unit", "Unit price", "Line total"];
  const idx = want.map((w) => s.columns.indexOf(w));
  return (
    <div className="overflow-x-auto" data-testid="po-lines">
      <table className="w-full border-collapse text-left">
        <caption className="sr-only">Lines</caption>
        <thead>
          <tr className="border-b border-[var(--w-line-2)]">
            {want.map((w) => (
              <th key={w} scope="col" className={`px-2 py-2.5 align-bottom leading-tight first:pl-0 last:pr-0 ${colRight(w) ? "text-right" : ""}`}>{w === "Ordered" ? "Qty ordered" : w === "Received" ? "Qty received" : w === "Invoiced" ? "Qty invoiced" : w}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {s.rows.map((r, ri) => (
            <tr key={ri} className="border-b border-border align-top">
              {idx.map((ci, k) => {
                const c = ci >= 0 ? r[ci] : null;
                return (
                  <td key={want[k]} className={`px-2 py-2.5 first:pl-0 last:pr-0 ${colRight(want[k]) || want[k] === "Item" || want[k] === "Unit" ? "whitespace-nowrap" : "min-w-[160px]"} ${colRight(want[k]) ? "text-right" : ""}`}>
                    {empty(c ?? null) ? <span className="text-muted">—</span> : <Cell c={c as BizCell} numeric={colRight(want[k])} />}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
      {idx.some((i) => i < 0) && <p className="mt-2 text-[14px] text-muted">Not in the records: {want.filter((_, k) => idx[k] < 0).join(", ")}.</p>}
      {s.note && <p className="mt-2 text-[14px] text-muted">{s.note}</p>}
      {/* a column the records fill for no line is said once, not left as a wall of dashes */}
      {(["Received", "Invoiced"] as const).some((w) => !hasAny(s.rows, s.columns.indexOf(w))) && (
        <p className="mt-2 text-[14px] text-muted">
          {(["Received", "Invoiced"] as const).filter((w) => !hasAny(s.rows, s.columns.indexOf(w))).join(" and ")} quantities are not recorded for these lines.
        </p>
      )}
    </div>
  );
}

/** How the page's lifecycle read went: a step's rows are said missing only once it has loaded. */
export type LifecycleRead = { loading: boolean; error: string | null; retry: () => void };

const dash = <span className="text-muted">—</span>;
const th = "py-2.5 pr-4 last:pr-0";
const td = "py-2.5 pr-4 last:pr-0";

/** An amount in its own currency; one the record holds without a currency says so. */
function amountText(amount: string | null | undefined, currency: string | null | undefined): string | null {
  if (amount == null || amount === "") return null;
  return currency ? formatMoney(amount, currency) : `${formatNumber(amount)} (currency not on record)`;
}

/** Paid / amount due, from the invoice's stored payment state and amount due (never its text). */
function paymentText(v: CitationValues | null | undefined): string | null {
  if (!v) return null;
  const due = amountText(v.amount_due, v.due_currency ?? v.currency);
  switch (v.payment) {
    case "paid": return "Paid in full";
    case "credit_applied": return "Credit applied";
    case "open": return due ? `${due} due${v.due_date ? ` by ${formatDate(v.due_date)}` : ""}` : null;
    case "credit": return due ? `Credit of ${due}` : null;
    case "unpaid": return "Unpaid";
    default: return null;
  }
}

function DocLink({ c, name }: { c: LifecycleCitation; name: string }) {
  const href = safeHref(c.open_url);
  return href ? <Link href={href} className="text-accent hover:underline">{name}</Link> : <>{name}</>;
}

/** Receipts or invoices: read states first, then each document's stored values in columns. */
function Documents({ title, step, read, emptyText, cols, row }: {
  title: "Receipts" | "Invoices"; step: LifecycleStep | undefined; read: LifecycleRead; emptyText: string;
  cols: string[]; row: (c: LifecycleCitation) => React.ReactNode[];
}) {
  const what = title.toLowerCase();
  const rows = step?.citations ?? [];
  let body: React.ReactNode;
  if (read.error) body = <LoadProblem message={`Couldn't read ${what}`} onRetry={read.retry} />;
  else if (read.loading) body = <p className="text-[14px] text-muted" aria-busy="true">Reading {what}…</p>;
  else if (!step) body = <p className="text-[14px] text-muted">The order&apos;s {what} were not read for this order.</p>;
  else if (rows.length === 0) body = <p className="text-[14px] text-muted">{step.state === "missing" ? emptyText : step.detail}</p>;
  else
    body = (
      <table className="w-full border-collapse text-left">
        <thead>
          <tr className="border-b border-[var(--w-line-2)]">
            {cols.map((h) => <th key={h} scope="col" className={`${th} ${/Amount|Quantity|Paid/.test(h) ? "text-right" : ""}`}>{h}</th>)}
          </tr>
        </thead>
        <tbody>
          {rows.map((c, i) => (
            <tr key={`${c.handle}-${i}`} className="border-b border-border">
              {row(c).map((cell, k) => <td key={cols[k]} className={`${td} ${/Amount|Quantity|Paid/.test(cols[k]) ? "text-right tabular-nums" : ""} whitespace-nowrap`}>{cell ?? dash}</td>)}
            </tr>
          ))}
        </tbody>
      </table>
    );
  return (
    <section data-testid={`po-${what}`}>
      <SectionTitle>{title}</SectionTitle>
      {body}
    </section>
  );
}

const day = (c: LifecycleCitation) => (c.date ? formatDate(c.date) : null);
const receiptRow = (c: LifecycleCitation) => [
  <DocLink key="n" c={c} name={c.values?.number ?? c.label} />, day(c),
  c.values?.quantity != null ? formatNumber(c.values.quantity) : null,
];
const invoiceRow = (c: LifecycleCitation) => [
  <DocLink key="n" c={c} name={c.values?.number ?? c.label} />, day(c),
  amountText(c.values?.amount, c.values?.currency), paymentText(c.values),
];

/** The one custody line that replaces the timeline chart: how many events, the need date, how late. */
export function custodyLine(c: Custody): string {
  const parts = [`${c.events.length} ${c.events.length === 1 ? "event" : "events"} on record`];
  if (c.due !== null) parts.push(`needed by ${dayLabel(c.due)}`);
  const late = c.gap ? c.gap[1] - c.gap[0] : 0;
  if (late > 0) parts.push(c.historical ? (c.historicalLabel ?? `historical, ${late} days since due`) : `${late} days late`);
  if (c.promises.length > 1) parts.push(`promise moved ${c.promises.length - 1} times`);
  return parts.join(" · ");
}

// the order's money as each system states it (the page's facts, each named by its system) and
// each system's own status word: shown as stated, never one chosen
const MONEY_FACT = /^(Total|Before tax|Tax|Outstanding with tax|Lines total|Received)\b/;
const SYSTEM_WORD = /^(FileMaker says|Portal says|BC says|Sage complete)$/;

export function PoDocument({ door, lifecycle, read, custody, number, linesVsHeader }: { door: BizPage; lifecycle: LifecyclePo | null; read: LifecycleRead; custody: Custody | null; number: string; linesVsHeader?: { lines: { amount: string; currency: string }; header: { amount: string; currency: string } } | null }) {
  const stepOf = (k: string) => lifecycle?.steps.find((s) => s.step === k);
  const moneyFacts = door.facts.filter((x) => MONEY_FACT.test(x.label));
  const total = moneyFacts[0]?.value ?? fact(door, "Total");
  const words = door.facts.filter((x) => SYSTEM_WORD.test(x.label));
  const beside = moneyFacts[0] && !moneyFacts[0].value.money && moneyFacts[0].value.text
    ? moneyFacts.slice(1).find((x) => /^Lines total\b/.test(x.label) && x.value.money) ?? null : null;
  const rest = moneyFacts.slice(1).filter((x) => x !== beside);
  return (
    <div className="space-y-8 py-5" data-testid="po-document">
      <section aria-label="Order header">
        <dl className="grid grid-cols-2 gap-x-8 gap-y-5 sm:grid-cols-4" data-testid="detail-stats">
          <Field label="PO number" value={{ text: door.title || number, day: null, number: null, money: null, href: null, hidden: false, why: null } as BizCell} />
          <Field label="Supplier" value={fact(door, "Supplier")} />
          <div>
            <Field label="Status" value={fact(door, "Status")} />
            {words.map((w) => (
              <dd key={w.label} className="mt-1 text-[14px] leading-5 text-muted" data-testid="system-status">
                {w.label} {w.value.text ?? ""}
              </dd>
            ))}
            {/* systems that state the same word: one line (the server's Status why), never a line each */}
            {words.length === 0 && fact(door, "Status")?.why && (
              <dd className="mt-1 text-[14px] leading-5 text-muted" data-testid="system-status">{fact(door, "Status")!.why}</dd>
            )}
          </div>
          <Field label="Ordered" value={fact(door, "Ordered", "Order date")} />
          <Field label="Needed by" value={fact(door, "Needed by")} />
          <Field label="Promised" value={fact(door, "Promised")} />
          <Field label="Buyer" value={fact(door, "Buyer", "Buyer name")} />
          {fact(door, "Days late") && <Field label="Days late" value={fact(door, "Days late")} />}
          <div>
            <dt className="text-[14px] leading-5 text-muted">{moneyFacts[0]?.label ?? door.facts.find((x) => x.label.startsWith("Total"))?.label ?? "Total"}</dt>
            <dd className="mt-0.5 text-[20px] leading-7 font-semibold tabular-nums text-fg" data-testid="po-total">{empty(total) ? <span className="text-[16px] font-normal text-muted">{NONE}</span> : total && !total.money && total.text ? <span className="text-[16px] font-medium">{total.text}</span> : <Cell c={total as BizCell} />}</dd>
          </div>
          {beside && (
            // the header holds no total: the lines' sum stands beside it as its own figure at the
            // same weight, never promoted to the order's total (rule 12-14; 12-15 walk, PO5482)
            <div data-testid="po-lines-beside">
              <dt className="text-[14px] leading-5 text-muted">{beside.label}</dt>
              <dd className="mt-0.5 text-[20px] leading-7 font-semibold tabular-nums text-fg"><Cell c={beside.value} /></dd>
            </div>
          )}
          <div>
            {rest.map((m) => (
              <dd key={m.label} className="mt-1 text-[14px] leading-5 text-muted tabular-nums" data-testid="po-money">
                {m.label}: <Cell c={m.value} />
              </dd>
            ))}
            {linesVsHeader && (
              <dd className="mt-1 text-[14px] leading-5 text-muted" data-testid="lines-vs-header">
                Lines add to {money(linesVsHeader.lines as never)}. Order header says {money(linesVsHeader.header as never)}
              </dd>
            )}
          </div>
        </dl>
      </section>
      <section>
        <SectionTitle>Lines</SectionTitle>
        <LinesTable door={door} />
      </section>
      <Documents title="Receipts" step={stepOf("received")} read={read} cols={["Receipt", "Date", "Quantity received"]} row={receiptRow} emptyText="No receipt is posted for this order." />
      {(() => {
        // two documents that do not fit together, stated as the facts they hold with links to
        // each, never a guessed cause or advice (prepaid, service, dropship and part receipts
        // fit the same facts; 12-15 review)
        const received = stepOf("received");
        const paid = (stepOf("invoiced")?.citations ?? []).filter((c) => c.values?.payment === "paid");
        if (read.loading || read.error || !received || (received.citations?.length ?? 0) > 0 || paid.length === 0) return null;
        return (
          <p data-testid="po-records-disagree" className="-mt-5 text-[14px] leading-5 text-fg">
            {paid.map((c, i) => (
              <span key={`${c.handle}-${i}`}>
                {i > 0 ? "; " : ""}Invoice <DocLink c={c} name={c.values?.number ?? c.label} />{c.date ? ` (${formatDate(c.date)})` : ""} is paid in full
              </span>
            ))}
            ; no receipt is posted for this order.
          </p>
        );
      })()}
      <Documents title="Invoices" step={stepOf("invoiced")} read={read} cols={["Invoice", "Date", "Amount", "Paid / amount due"]} row={invoiceRow} emptyText="No supplier invoice is on record for this order." />
      <p className="text-[14px] text-muted" data-testid="po-sources">
        {door.sources}
        {custody ? <> · <span data-testid="po-custody">{custodyLine(custody)}</span></> : null}
      </p>
    </div>
  );
}
