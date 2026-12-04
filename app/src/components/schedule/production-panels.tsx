"use client";

// The production manager's sections of the Schedule page: runs this week and next with
// their readiness, QC holds, customer orders late or at risk, and inbound supply. Every
// row opens its source record; numbers come straight from /api/schedule/overview.

import Link from "next/link";
import { useMemo, useState } from "react";
import { ArrowUpRight, ExternalLink, Sparkles } from "@/lib/icons";
import { formatDate, safeHref } from "@/lib/format";
import type {
  RunCheckState,
  RunVerdict,
  RunWeek,
  ScheduleInbound,
  ScheduleOpenBacklog,
  ScheduleOrderAtRisk,
  ScheduleQcHold,
  ScheduleRun,
  ScheduleRunSummary,
} from "./types";

export function formatMoney(amount: string | null | undefined, currency?: string | null): string {
  if (!amount) return "Not measured";
  const num = Number(amount);
  if (!Number.isFinite(num)) return amount;
  const formatted = new Intl.NumberFormat("en-CA", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  }).format(num);
  return currency ? `${currency} $${formatted}` : `$${formatted}`;
}

export function formatCount(val: number | null | undefined): string {
  if (val === null || val === undefined) return "Not measured";
  return new Intl.NumberFormat("en-CA").format(val);
}

export function plural(n: number, word: string, many?: string): string {
  return `${formatCount(n)} ${n === 1 ? word : (many ?? `${word}s`)}`;
}

/** Rows a table shows before "Show all"; the full count is always on the button. */
export const ROWS_SHOWN = 12;

function ShowAll({ total, open, onToggle, noun }: { total: number; open: boolean; onToggle: () => void; noun: string }) {
  if (total <= ROWS_SHOWN) return null;
  return (
    <div className="border-t border-border px-4 py-2 text-[12px]">
      <button type="button" onClick={onToggle} className="font-medium text-fg hover:underline">
        {open ? `Show the first ${ROWS_SHOWN}` : `Show all ${formatCount(total)} ${noun}`}
      </button>
    </div>
  );
}

const LINK_CLASS =
  "inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-0.5 text-[11.5px] font-medium text-fg hover:bg-hover";

export function RecordLink({ href, label = "Open record" }: { href: string; label?: string }) {
  const safe = safeHref(href);
  if (!safe) return null;
  if (safe.startsWith("https://")) {
    return (
      <a href={safe} target="_blank" rel="noopener noreferrer" className={LINK_CLASS}>
        {label}
        <ArrowUpRight className="size-3" aria-hidden />
      </a>
    );
  }
  return (
    <Link href={safe} className={LINK_CLASS}>
      {label}
      <ArrowUpRight className="size-3" aria-hidden />
    </Link>
  );
}

function AskButton({ onClick, label = "Ask" }: { onClick: () => void; label?: string }) {
  return (
    <button
      type="button"
      onClick={onClick}
      className="inline-flex items-center gap-1 rounded-md border border-accent/35 bg-accent-soft px-2 py-0.5 text-[11.5px] font-medium text-accent hover:opacity-90"
    >
      <Sparkles className="size-3" aria-hidden />
      {label}
    </button>
  );
}

function Section({
  title,
  subtitle,
  label,
  testId,
  children,
  aside,
}: {
  title: string;
  subtitle?: React.ReactNode;
  label: string;
  testId: string;
  children: React.ReactNode;
  aside?: React.ReactNode;
}) {
  return (
    <section aria-label={label} data-testid={testId} className="rounded-xl border border-border bg-surface">
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-border px-4 py-3">
        <div>
          <h2 className="text-[15px] font-semibold text-fg">{title}</h2>
          {subtitle && <div className="mt-0.5 text-[12px] text-muted">{subtitle}</div>}
        </div>
        {aside}
      </div>
      {children}
    </section>
  );
}

function Tabs<K extends string>({
  tabs,
  active,
  onChange,
  label,
}: {
  tabs: ReadonlyArray<{ key: K; label: string; count: number }>;
  active: K;
  onChange: (k: K) => void;
  label: string;
}) {
  return (
    <div className="flex flex-wrap gap-1.5 border-b border-border bg-bg/50 px-4 py-2" role="tablist" aria-label={label}>
      {tabs.map((t) => (
        <button
          key={t.key}
          type="button"
          role="tab"
          aria-selected={active === t.key}
          onClick={() => onChange(t.key)}
          className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[12px] font-medium ${
            active === t.key
              ? "border-accent/40 bg-accent-soft text-accent"
              : "border-border bg-surface text-muted hover:bg-hover hover:text-fg"
          }`}
        >
          {t.label}
          <span className="rounded bg-surface-2 px-1.5 py-0.5 text-[11px] tabular-nums text-fg">{t.count}</span>
        </button>
      ))}
    </div>
  );
}

const CHECK_CLASS: Record<RunCheckState, string> = {
  ok: "border-ok/30 bg-ok-soft text-ok",
  wait: "border-risk/30 bg-risk-soft text-risk",
  blocked: "border-late/30 bg-late-soft text-late",
  unknown: "border-border bg-surface-2 text-muted",
};

const CHECK_NAME: Record<ScheduleRun["checks"][number]["key"], string> = {
  bulk: "Bulk",
  qc: "QC",
  materials: "Materials",
};

const VERDICT: Record<RunVerdict, { label: string; cls: string }> = {
  done: { label: "Made", cls: "text-ok" },
  ready: { label: "Ready", cls: "text-ok" },
  waiting: { label: "Waiting", cls: "text-risk" },
  blocked: { label: "Blocked", cls: "text-late" },
  unchecked: { label: "Not fully checked", cls: "text-muted" },
};

const WEEK_TABS: ReadonlyArray<{ key: RunWeek; label: string }> = [
  { key: "this", label: "This week" },
  { key: "next", label: "Next week" },
  { key: "behind", label: "Last week, not marked made" },
];

export function RunsPanel({
  runs,
  summary,
  onAsk,
}: {
  runs: ScheduleRun[];
  summary: ScheduleRunSummary | null | undefined;
  onAsk: (run: ScheduleRun) => void;
}) {
  const [week, setWeek] = useState<RunWeek>("this");
  const [allRuns, setAllRuns] = useState(false);
  const counts = useMemo(() => {
    const c: Record<RunWeek, number> = { behind: 0, this: 0, next: 0 };
    for (const r of runs) c[r.week] += 1;
    return c;
  }, [runs]);
  const inWeek = runs.filter((r) => r.week === week);
  const shown = allRuns ? inWeek : inWeek.slice(0, ROWS_SHOWN);
  if (!summary) {
    return (
      <Section title="Runs this week and next" label="Runs" testId="schedule-runs">
        <p className="p-4 text-[13px] text-muted">Runs are not measured for this reader.</p>
      </Section>
    );
  }
  return (
    <Section
      title="Runs this week and next"
      label="Runs"
      testId="schedule-runs"
      subtitle={
        <span className="tabular-nums">
          This week {formatDate(summary.week_start)} to {formatDate(summary.week_end)}:{" "}
          {plural(summary.this_week, "run")}, {formatCount(summary.this_week_done)} made,{" "}
          {formatCount(summary.this_week_ready)} ready, {formatCount(summary.this_week_waiting)} waiting,{" "}
          {formatCount(summary.this_week_blocked)} blocked, {formatCount(summary.this_week_unchecked)} not fully checked.
        </span>
      }
    >
      <Tabs
        label="Run weeks"
        active={week}
        onChange={(k) => {
          setWeek(k);
          setAllRuns(false);
        }}
        tabs={WEEK_TABS.map((t) => ({ ...t, count: counts[t.key] }))}
      />
      {shown.length === 0 ? (
        <p className="p-6 text-center text-[13px] text-muted">No runs in this group.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[860px] border-collapse text-left text-[12.5px]">
            <thead>
              <tr className="border-b border-border bg-bg/40 text-[11px] font-semibold tracking-wide text-muted uppercase">
                <th className="px-4 py-2">Date</th>
                <th className="px-3 py-2">Run</th>
                <th className="px-3 py-2">Portal status</th>
                <th className="px-3 py-2">Readiness</th>
                <th className="px-4 py-2 text-right">Open</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {shown.map((r) => (
                <tr key={r.run_id} data-testid={`run-row-${r.code}`} className="align-top hover:bg-hover/60">
                  <td className="whitespace-nowrap px-4 py-2.5 tabular-nums">
                    {formatDate(r.scheduled_date)}
                    {r.days_behind ? (
                      <div className="text-[11px] text-late">{plural(r.days_behind, "day")} past</div>
                    ) : null}
                  </td>
                  <td className="max-w-[300px] px-3 py-2.5">
                    <div className="font-medium text-fg">
                      {r.code}
                      <span className="ml-1.5 text-[11px] font-normal text-muted">
                        {r.kind === "bulk" ? "Bulk batch" : "Fill and pack"}
                      </span>
                    </div>
                    {r.product && <div className="text-[11.5px] text-muted">{r.product}</div>}
                    {r.waiting_runs && r.waiting_runs.length > 0 && (
                      <div className="text-[11px] text-muted">Feeds {r.waiting_runs.join(", ")}</div>
                    )}
                    {r.order_ref && <div className="text-[11px] text-muted">Order noted: {r.order_ref}</div>}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-[12px] text-fg">{r.status}</td>
                  <td className="px-3 py-2.5">
                    <div className={`text-[12px] font-semibold ${VERDICT[r.verdict].cls}`}>{VERDICT[r.verdict].label}</div>
                    <div className="mt-1 flex flex-wrap gap-1">
                      {r.checks.map((c) => (
                        <span
                          key={c.key}
                          title={c.label}
                          className={`rounded-md border px-1.5 py-0.5 text-[10.5px] ${CHECK_CLASS[c.state]}`}
                        >
                          {CHECK_NAME[c.key]}: {c.label}
                        </span>
                      ))}
                    </div>
                  </td>
                  <td className="whitespace-nowrap px-4 py-2.5 text-right">
                    <div className="inline-flex gap-1.5">
                      <RecordLink href={r.open_url} />
                      <AskButton onClick={() => onAsk(r)} />
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <ShowAll total={inWeek.length} open={allRuns} onToggle={() => setAllRuns((v) => !v)} noun="runs" />
      <div className="space-y-0.5 border-t border-border px-4 py-2 text-[11.5px] text-muted">
        {summary.note && <p>{summary.note}</p>}
        {(summary.replanned ?? 0) + (summary.older_unmade ?? 0) > 0 && (
          <p className="tabular-nums">
            Not listed: {plural(summary.replanned ?? 0, "run")} dated before this week with a later run of the same item
            scheduled, and {plural(summary.older_unmade ?? 0, "run")} dated two to eight weeks ago and never marked made.
          </p>
        )}
      </div>
    </Section>
  );
}

export function QcHoldsPanel({ holds, olderCount }: { holds: ScheduleQcHold[]; olderCount: number | null | undefined }) {
  const [showOld, setShowOld] = useState(false);
  const recent = holds.filter((h) => !h.stale);
  const old = holds.filter((h) => h.stale);
  const shown = showOld ? holds : recent;
  return (
    <Section
      title="QC holds"
      label="QC holds"
      testId="schedule-qc-holds"
      subtitle="Batches that are made but QC has not released. Unmade batches show On-Hold in the Portal until release, so they are not counted here."
    >
      {shown.length === 0 ? (
        <p className="p-4 text-[13px] text-muted">No made batch is waiting on QC release.</p>
      ) : (
        <ul className="divide-y divide-border">
          {shown.map((h) => (
            <li key={h.batch_code} data-testid={`qc-hold-${h.batch_code}`} className="flex items-start justify-between gap-3 px-4 py-2.5">
              <div className="min-w-0 text-[12.5px]">
                <div className="font-medium text-fg">
                  {h.batch_code}
                  {h.product ? <span className="font-normal text-muted"> {h.product}</span> : null}
                </div>
                <div className="text-[11.5px] text-muted tabular-nums">
                  {h.made_date ? `Made ${formatDate(h.made_date)}, waiting ${plural(h.days_waiting ?? 0, "day")}` : "Made, date not stated"}
                </div>
                {h.blocked_orders && h.blocked_orders.length > 0 && (
                  <div className="text-[11.5px] font-medium text-late">Holding order {h.blocked_orders.join(", ")}</div>
                )}
                {h.waiting_runs.length > 0 && (
                  <div className="text-[11.5px] text-late">Runs waiting: {h.waiting_runs.join(", ")}</div>
                )}
                {(h.tested_by || h.checked_by) && (
                  <div className="text-[11.5px] text-muted">
                    {[h.tested_by ? `Tested by ${h.tested_by}` : "", h.checked_by ? `checked by ${h.checked_by}` : ""]
                      .filter(Boolean)
                      .join(", ")}
                  </div>
                )}
              </div>
              <RecordLink href={h.open_url} />
            </li>
          ))}
        </ul>
      )}
      {old.length > 0 && (
        <div className="border-t border-border px-4 py-2 text-[11.5px] text-muted">
          <button type="button" onClick={() => setShowOld((v) => !v)} className="font-medium text-fg hover:underline">
            {showOld ? "Hide" : "Show"} {plural(olderCount ?? old.length, "older hold")}
          </button>{" "}
          made over two months ago and never released; likely to close.
        </div>
      )}
    </Section>
  );
}

const ORDER_TABS: ReadonlyArray<{ key: ScheduleOrderAtRisk["risk"]; label: string }> = [
  { key: "late", label: "Late" },
  { key: "due_soon", label: "Due in the next two weeks" },
  { key: "undated", label: "No ship date" },
];

export function OrdersPanel({
  orders,
  total,
  backlog,
  onAsk,
}: {
  orders: ScheduleOrderAtRisk[];
  total: number;
  backlog: ScheduleOpenBacklog;
  onAsk: (order: ScheduleOrderAtRisk) => void;
}) {
  const [risk, setRisk] = useState<ScheduleOrderAtRisk["risk"]>("late");
  const [showStale, setShowStale] = useState(false);
  const [allOrders, setAllOrders] = useState(false);
  const counts = useMemo(() => {
    const c = { late: 0, due_soon: 0, undated: 0 };
    for (const o of orders) if (!o.stale) c[o.risk] += 1;
    return c;
  }, [orders]);
  const inTab = orders.filter((o) => o.risk === risk);
  const staleInTab = inTab.filter((o) => o.stale).length;
  const listed = showStale ? inTab : inTab.filter((o) => !o.stale);
  const shown = allOrders ? listed : listed.slice(0, ROWS_SHOWN);
  return (
    <Section
      title="Customer orders late or at risk"
      label="Customer orders late or at risk"
      testId="schedule-orders"
      subtitle={
        <span className="tabular-nums">
          {plural(backlog.to_ship_count ?? 0, "open order")} with goods to ship, {formatCount(backlog.active_count ?? 0)} with
          activity in the last two months. Test records are left out.
        </span>
      }
    >
      <Tabs
        label="Order risk"
        active={risk}
        onChange={(k) => {
          setRisk(k);
          setShowStale(false);
          setAllOrders(false);
        }}
        tabs={ORDER_TABS.map((t) => ({ ...t, count: counts[t.key] }))}
      />
      {risk === "undated" && backlog.undated_reason && (
        <p className="border-b border-border px-4 py-2 text-[11.5px] text-muted">
          Why no ship date: {backlog.undated_reason} Listed oldest first so long-open orders get a date or get closed.
        </p>
      )}
      {shown.length === 0 ? (
        <p className="p-6 text-center text-[13px] text-muted">No orders in this group.</p>
      ) : (
        <div className="overflow-x-auto">
          <table className="w-full min-w-[820px] border-collapse text-left text-[12.5px]">
            <thead>
              <tr className="border-b border-border bg-bg/40 text-[11px] font-semibold tracking-wide text-muted uppercase">
                <th className="px-4 py-2">Order</th>
                <th className="px-3 py-2">Dates</th>
                <th className="px-3 py-2 text-right">Value</th>
                <th className="px-3 py-2">Salesperson</th>
                <th className="px-4 py-2 text-right">Open</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border">
              {shown.map((o) => (
                <tr key={`${o.risk}:${o.order_number}`} data-testid={`order-row-${o.order_number}`} className="align-top hover:bg-hover/60">
                  <td className="max-w-[300px] px-4 py-2.5">
                    <div className="font-medium text-fg">{o.order_number}</div>
                    <div className="text-[11.5px] text-muted">{o.customer}</div>
                    {o.stale && <div className="text-[11px] text-muted">{o.risk === "late" ? "Not live: not in the late count" : "No activity in two months"}</div>}
                  </td>
                  <td className="px-3 py-2.5 text-[12px] text-fg">{o.why}</td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-right tabular-nums">
                    {o.value && o.currency ? formatMoney(o.value, o.currency) : <span className="text-muted">Not stated</span>}
                  </td>
                  <td className="whitespace-nowrap px-3 py-2.5 text-[12px] text-muted">{o.salesperson || "Not stated"}</td>
                  <td className="whitespace-nowrap px-4 py-2.5 text-right">
                    <div className="inline-flex gap-1.5">
                      <RecordLink href={o.open_url} />
                      {(() => {
                        const ext = safeHref(o.external_url);
                        return ext ? (
                          <a
                            href={ext}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center rounded-md border border-border bg-bg px-1.5 py-0.5 text-muted hover:bg-hover hover:text-fg"
                          >
                            <ExternalLink className="size-3" aria-hidden />
                            <span className="sr-only">Open in Portal</span>
                          </a>
                        ) : null;
                      })()}
                      <AskButton onClick={() => onAsk(o)} label="Status" />
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <ShowAll total={listed.length} open={allOrders} onToggle={() => setAllOrders((v) => !v)} noun="orders" />
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-border px-4 py-2 text-[11.5px] text-muted tabular-nums">
        {staleInTab > 0 ? (
          <button type="button" onClick={() => setShowStale((v) => !v)} className="font-medium text-fg hover:underline">
            {showStale ? "Hide" : "Show"} {plural(staleInTab, "order")} {risk === "late" ? "not live, left out of the late count" : "with no activity in two months"}
          </button>
        ) : (
          <span />
        )}
        {total > orders.length && <span>Showing {formatCount(orders.length)} of {formatCount(total)}</span>}
      </div>
    </Section>
  );
}

export function InboundPanel({ inbound }: { inbound: ScheduleInbound | null | undefined }) {
  const [showAll, setShowAll] = useState(false);
  if (!inbound) {
    return (
      <Section title="Inbound supply" label="Inbound supply" testId="schedule-inbound">
        <p className="p-4 text-[13px] text-muted">Inbound supply is not measured for this reader.</p>
      </Section>
    );
  }
  const dated = inbound.pos.filter((p) => p.expected_date || p.late);
  const undated = inbound.pos.filter((p) => !p.expected_date && !p.late && !p.stale);
  const list = showAll ? [...dated, ...undated] : [...dated, ...undated.slice(0, 5)];
  return (
    <Section
      title="Inbound supply"
      label="Inbound supply"
      testId="schedule-inbound"
      subtitle={
        <span className="tabular-nums">
          {plural(inbound.open_pos, "open purchase order")}: {formatCount(inbound.late)} late,{" "}
          {formatCount(inbound.due_in_window)} due by the end of next week, {formatCount(inbound.no_date)} with no
          supplier date. {plural(inbound.received_7d, "receipt")} in the last 7 days.
        </span>
      }
    >
      <ul className="divide-y divide-border">
        {list.map((p) => (
          <li key={p.po_number} data-testid={`inbound-po-${p.po_number}`} className="flex items-start justify-between gap-3 px-4 py-2 text-[12.5px]">
            <div className="min-w-0">
              <div className="font-medium text-fg">
                {p.po_number} <span className="font-normal text-muted">{p.supplier}</span>
              </div>
              <div className={`text-[11.5px] tabular-nums ${p.late ? "text-late" : "text-muted"}`}>
                {p.expected_date
                  ? `${p.late ? "Was expected" : "Expected"} ${formatDate(p.expected_date)} (${p.expected_basis})`
                  : `No supplier date; ordered ${p.order_date ? formatDate(p.order_date) : "on a date not stated"}`}
                {p.purchaser ? `, bought by ${p.purchaser}` : ""}
              </div>
            </div>
            <RecordLink href={p.open_url} />
          </li>
        ))}
      </ul>
      {(undated.length > 5 || inbound.no_date > inbound.no_date_active) && (
        <div className="border-t border-border px-4 py-2 text-[11.5px] text-muted">
          {undated.length > 5 && (
            <button type="button" onClick={() => setShowAll((v) => !v)} className="font-medium text-fg hover:underline">
              {showAll ? "Show fewer" : `Show all ${formatCount(undated.length)} recent orders with no supplier date`}
            </button>
          )}
          {inbound.no_date > inbound.no_date_active && (
            <p className="tabular-nums">
              {plural(inbound.no_date - inbound.no_date_active, "older order")} with no supplier date and no activity in
              two months are counted above, not listed.
            </p>
          )}
        </div>
      )}
      {inbound.receipts.length > 0 && (
        <div className="border-t border-border px-4 py-2">
          <p className="text-[11px] font-semibold tracking-wide text-muted uppercase">Received in the last 7 days</p>
          <ul className="mt-1 space-y-0.5 text-[12px]">
            {inbound.receipts.slice(0, 8).map((r) => (
              <li key={r.handle ?? `${r.system}:${r.receipt_number}:${r.received_date}`} className="flex items-center justify-between gap-2">
                <span className="min-w-0 truncate">
                  <span className="tabular-nums text-muted">{r.received_date ? formatDate(r.received_date) : ""}</span>{" "}
                  {r.supplier || "Supplier not stated"}
                  {r.po_number ? (
                    <span className="text-muted"> for {/^po/i.test(r.po_number) ? r.po_number : `PO ${r.po_number}`}</span>
                  ) : null}
                  <span className="text-muted"> ({r.system})</span>
                </span>
                <RecordLink href={r.open_url} label="Open" />
              </li>
            ))}
          </ul>
          {inbound.receipts.length > 8 && (
            <p className="mt-1 text-[11px] text-muted tabular-nums">
              {plural(inbound.receipts.length - 8, "more receipt")} this week.
            </p>
          )}
        </div>
      )}
      {inbound.note && <p className="border-t border-border px-4 py-2 text-[11.5px] text-muted">{inbound.note}</p>}
    </Section>
  );
}
