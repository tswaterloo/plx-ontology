"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowUpRight,
  Clock,
  ExternalLink,
  Layers,
  MessageSquare,
  Package,
  RefreshCw,
  Search,
  Sparkles,
  TrendingUp,
  Users,
  X,
} from "lucide-react";
import { LoadProblem } from "@/components/ui/notice";
import { readPath } from "@/lib/api";
import { askPortHref, portToAsk } from "@/lib/ask-port";
import { plainError } from "@/lib/errors";
import { leftOutLines } from "@/lib/left-out";
import { formatDate } from "@/lib/format";
import {
  InboundPanel,
  OrdersPanel,
  QcHoldsPanel,
  RunsPanel,
  formatCount,
  formatMoney,
  plural,
} from "./production-panels";
import type {
  AreaKindKey,
  BlockerCategoryKey,
  BlockerGroupKey,
  ScheduleBlockerItem,
  ScheduleOpenBacklog,
  ScheduleOrderAtRisk,
  ScheduleOverviewResponse,
  ScheduleRun,
} from "./types";

export type * from "./types";

const BLOCKER_TABS: ReadonlyArray<{
  key: BlockerCategoryKey | "all";
  label: string;
}> = [
  { key: "all", label: "All Blockers" },
  { key: "qc_hold", label: "QC Hold" },
  { key: "late_order", label: "Late Orders" },
  { key: "material_po", label: "Material / PO" },
  { key: "waiting_on_people", label: "Waiting on People" },
  { key: "overdue_task", label: "Overdue Tasks" },
];

const CATEGORY_LABEL: Record<BlockerCategoryKey, string> = {
  qc_hold: "QC Hold",
  late_order: "Late Order",
  material_po: "Material / PO",
  waiting_on_people: "Waiting on People",
  overdue_task: "Overdue Task",
};

const AREA_KIND_LABEL: Record<AreaKindKey, string> = {
  department: "Department",
  planner_plan: "Planner",
  mc_project: "Mission Control",
};

function ageBadgeClass(ageDays: number | null): string {
  if (ageDays === null) return "border-border bg-surface-2 text-muted";
  if (ageDays >= 30) return "border-late/30 bg-late-soft text-late";
  if (ageDays >= 7) return "border-risk/30 bg-risk-soft text-risk";
  return "border-border-strong bg-surface-2 text-fg";
}

function categoryBadgeClass(cat: BlockerCategoryKey): string {
  switch (cat) {
    case "qc_hold":
      return "border-late/30 bg-late-soft text-late";
    case "material_po":
      return "border-risk/30 bg-risk-soft text-risk";
    case "late_order":
      return "border-late/30 bg-late-soft text-late";
    case "waiting_on_people":
      return "border-accent/30 bg-accent-soft text-accent";
    case "overdue_task":
      return "border-border-strong bg-surface-2 text-fg";
  }
}

function formatRate(rate: string | null | undefined): string {
  if (!rate) return "Not measured";
  const num = Number(rate);
  if (!Number.isFinite(num)) return rate;
  return num.toFixed(4);
}

function buildOverviewUrl(params: {
  category: BlockerCategoryKey | "all";
  area: string;
  limit: number;
  offset: number;
  refresh?: boolean;
  group?: BlockerGroupKey;
}): string {
  const qs = new URLSearchParams();
  if (params.group === "stale") qs.set("group", "stale");
  if (params.category !== "all") qs.set("category", params.category);
  const trimmed = params.area.trim();
  if (trimmed) qs.set("area", trimmed);
  qs.set("limit", String(params.limit));
  qs.set("offset", String(params.offset));
  if (params.refresh) qs.set("refresh", "1");
  return `/api/schedule/overview?${qs.toString()}`;
}

const PAGE_SIZE = 25;

/** What the late-orders measure leaves out, in its own words: the same lines Home's card shows. */
function LateLeftOut({ items }: { items: ScheduleOpenBacklog["late_left_out"] | undefined }) {
  const lines = leftOutLines(items);
  if (lines.length === 0) return null;
  return (
    <ul className="mt-1 space-y-0.5 text-[11.5px] text-muted tabular-nums" data-testid="late-left-out">
      {lines.map((line) => (
        <li key={line}>{line}</li>
      ))}
    </ul>
  );
}

export function ProductivityHub() {
  const router = useRouter();
  const [category, setCategory] = useState<BlockerCategoryKey | "all">("all");
  const [areaQuery, setAreaQuery] = useState("");
  const [appliedArea, setAppliedArea] = useState("");
  const [offset, setOffset] = useState(0);
  const [data, setData] = useState<ScheduleOverviewResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const reqSeq = useRef(0);

  const load = useCallback(
    async (opts?: { refresh?: boolean; append?: boolean; nextOffset?: number }) => {
      const seq = ++reqSeq.current;
      const useOffset = opts?.nextOffset ?? (opts?.append ? offset : 0);
      if (opts?.refresh) {
        setRefreshing(true);
      } else if (!opts?.append) {
        setLoading(true);
      }
      setError(null);
      try {
        const url = buildOverviewUrl({
          category,
          area: appliedArea,
          limit: PAGE_SIZE,
          offset: useOffset,
          refresh: opts?.refresh,
        });
        const resp = await readPath<ScheduleOverviewResponse>(url);
        if (seq !== reqSeq.current) return;
        setData((prev) => {
          if (opts?.append && prev) {
            const seen = new Set(prev.blockers.map((b) => b.blocker_id));
            const merged = [...prev.blockers];
            for (const item of resp.blockers) {
              if (!seen.has(item.blocker_id)) {
                merged.push(item);
                seen.add(item.blocker_id);
              }
            }
            return { ...resp, blockers: merged };
          }
          return resp;
        });
        setOffset(useOffset);
      } catch (err) {
        if (seq !== reqSeq.current) return;
        setError(plainError(err));
      } finally {
        if (seq === reqSeq.current) {
          setLoading(false);
          setRefreshing(false);
        }
      }
    },
    [category, appliedArea, offset],
  );

  useEffect(() => {
    void load({ nextOffset: 0 });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [category, appliedArea]);

  const handleSearchSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    setAppliedArea(areaQuery.trim());
  };

  const handleFilterByArea = (areaName: string) => {
    setAreaQuery(areaName);
    setAppliedArea(areaName);
  };

  const handleClearArea = () => {
    setAreaQuery("");
    setAppliedArea("");
  };

  const handleAskUnblock = (blocker: ScheduleBlockerItem) => {
    const ownerLine = blocker.owner_name
      ? `${blocker.owner_name}${blocker.owner_department ? ` (${blocker.owner_department})` : ""}`
      : "Unassigned";
    const ageLine = blocker.age_days !== null ? `${blocker.age_days} days` : "Age not recorded";
    const prompt = [
      `Help unblock ${blocker.record_label}: ${blocker.title}.`,
      `Category: ${CATEGORY_LABEL[blocker.category]} · Owner: ${ownerLine} · Age: ${ageLine}.`,
      `Why it is flagged: ${blocker.why}.`,
      `Give me the exact evidence, who owns the next step, and options A/B/C to unblock it with a ready draft message.`,
    ].join(" ");
    const port = portToAsk({
      kind: "followup",
      title: `Unblock ${blocker.record_label}`,
      subtitle: blocker.title,
      backHref: "/assist",
      backLabel: "Schedule & Productivity",
      objectId: blocker.handle ?? undefined,
      source: blocker.system,
      prefillPrompt: prompt,
      autoSubmit: false,
      metadata: [
        { label: "Category", value: CATEGORY_LABEL[blocker.category] },
        { label: "Responsible", value: ownerLine },
        { label: "Age", value: ageLine },
        ...(blocker.due_date ? [{ label: "Due Date", value: blocker.due_date }] : []),
        ...(blocker.value && blocker.currency
          ? [{ label: "Value", value: formatMoney(blocker.value, blocker.currency) }]
          : []),
      ],
      summaryMarkdown: `**Why blocked:** ${blocker.why}`,
    });
    router.push(askPortHref(port.id));
  };

  const handleAskRun = (run: ScheduleRun) => {
    const checks = run.checks.map((c) => `${c.key}: ${c.label}`).join("; ");
    const port = portToAsk({
      kind: "followup",
      title: `Run ${run.code}`,
      subtitle: run.product ?? run.code,
      backHref: "/assist",
      backLabel: "Schedule & Productivity",
      objectId: run.handle ?? undefined,
      source: "Portal",
      prefillPrompt: [
        `Is run ${run.code}${run.product ? ` (${run.product})` : ""}, scheduled ${run.scheduled_date}, ready to go?`,
        `The Portal says ${run.status}; ${checks}.`,
        `Check its bulk batch, QC release, materials and labels against the records and mail, say what is missing and who owns it, with the exact sources.`,
      ].join(" "),
      autoSubmit: false,
      metadata: [
        { label: "Scheduled", value: run.scheduled_date },
        { label: "Status", value: run.status },
        ...(run.batch_code ? [{ label: "Bulk batch", value: run.batch_code }] : []),
      ],
      summaryMarkdown: `**Readiness:** ${run.verdict_label}`,
    });
    router.push(askPortHref(port.id));
  };

  const handleAskOrder = (order: ScheduleOrderAtRisk) => {
    const port = portToAsk({
      kind: "followup",
      title: `Status of ${order.order_number}`,
      subtitle: order.customer,
      backHref: "/assist",
      backLabel: "Schedule & Productivity",
      objectId: order.handle ?? undefined,
      source: "Sage",
      prefillPrompt: [
        `What is the status of order ${order.order_number} for ${order.customer}? ${order.why}.`,
        `Trace its runs, batches, QC and shipments with the exact records and mail, and give me a short status I can send the account manager.`,
      ].join(" "),
      autoSubmit: false,
      metadata: [
        { label: "Customer", value: order.customer },
        ...(order.required_date ? [{ label: "Required", value: order.required_date }] : []),
        ...(order.value && order.currency ? [{ label: "Value", value: formatMoney(order.value, order.currency) }] : []),
      ],
      summaryMarkdown: `**Why it is listed:** ${order.why}`,
    });
    router.push(askPortHref(port.id));
  };

  const [staleOpen, setStaleOpen] = useState(false);
  const [stale, setStale] = useState<ScheduleOverviewResponse | null>(null);
  const [staleError, setStaleError] = useState<string | null>(null);
  const loadStale = useCallback(
    async (nextOffset: number) => {
      setStaleError(null);
      try {
        const resp = await readPath<ScheduleOverviewResponse>(
          buildOverviewUrl({ category, area: appliedArea, limit: PAGE_SIZE, offset: nextOffset, group: "stale" }),
        );
        setStale((prev) =>
          nextOffset > 0 && prev ? { ...resp, blockers: [...prev.blockers, ...resp.blockers] } : resp,
        );
      } catch (err) {
        setStaleError(plainError(err));
      }
    },
    [category, appliedArea],
  );
  useEffect(() => {
    setStale(null);
    if (staleOpen) void loadStale(0);
  }, [staleOpen, loadStale]);

  const renderBlockerTable = (rows: ScheduleBlockerItem[], testPrefix = "blocker-row-") => (
            <table className="w-full min-w-[820px] border-collapse text-left text-[12.5px]">
              <thead>
                <tr className="border-b border-border bg-bg/40 text-[11px] font-semibold tracking-wide text-muted uppercase">
                  <th className="px-4 py-2.5">Age</th>
                  <th className="px-3 py-2.5">Blocker &amp; Record</th>
                  <th className="px-3 py-2.5">Responsible</th>
                  <th className="px-3 py-2.5">Why It Is Blocked</th>
                  <th className="px-4 py-2.5 text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {rows.map((b) => (
                  <tr
                    key={b.blocker_id}
                    data-testid={`${testPrefix}${b.blocker_id}`}
                    className="align-top transition-colors hover:bg-hover/60"
                  >
                    <td className="whitespace-nowrap px-4 py-3">
                      <span
                        className={`inline-flex items-center rounded-md border px-2 py-0.5 text-[11.5px] font-semibold tabular-nums ${ageBadgeClass(b.age_days)}`}
                      >
                        {b.age_days !== null ? `${b.age_days}d` : "No date"}
                      </span>
                      {b.due_date && (
                        <div className="mt-1 text-[11px] text-muted tabular-nums">
                          Due {b.due_date}
                        </div>
                      )}
                    </td>
                    <td className="max-w-[280px] px-3 py-3">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <span
                          className={`inline-flex items-center rounded-md border px-1.5 py-0.5 text-[10.5px] font-medium ${categoryBadgeClass(b.category)}`}
                        >
                          {CATEGORY_LABEL[b.category]}
                        </span>
                        <span className="text-[11px] text-muted">{b.system}</span>
                        {b.value && b.currency && (
                          <span className="text-[11px] font-medium text-fg tabular-nums">
                            · {formatMoney(b.value, b.currency)}
                          </span>
                        )}
                      </div>
                      <div className="mt-1 font-medium text-fg">{b.title}</div>
                      {b.impact && <div className="mt-0.5 text-[11.5px] font-medium text-fg/80">{b.impact}</div>}
                      {b.area && (
                        <div className="mt-0.5 text-[11.5px] text-muted">{b.area}</div>
                      )}
                    </td>
                    <td className="whitespace-nowrap px-3 py-3">
                      <div className="font-medium text-fg">
                        {b.owner_name || "Unassigned"}
                      </div>
                      {b.owner_department && (
                        <div className="text-[11px] text-muted">{b.owner_department}</div>
                      )}
                    </td>
                    <td className="max-w-[340px] px-3 py-3 text-[12px] leading-relaxed text-fg/90">
                      {b.why}
                    </td>
                    <td className="whitespace-nowrap px-4 py-3 text-right">
                      <div className="inline-flex flex-wrap items-center justify-end gap-1.5">
                        {b.open_url.startsWith("http") ? (
                          <a
                            href={b.open_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2.5 py-1 text-[11.5px] font-medium text-fg hover:bg-hover"
                          >
                            Open Record
                            <ArrowUpRight className="size-3" aria-hidden />
                          </a>
                        ) : (
                          <Link
                            href={b.open_url}
                            className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2.5 py-1 text-[11.5px] font-medium text-fg hover:bg-hover"
                          >
                            Open Record
                            <ArrowUpRight className="size-3" aria-hidden />
                          </Link>
                        )}
                        {b.external_url && b.external_url !== b.open_url && (
                          <a
                            href={b.external_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            title={b.external_label || "Open in original system"}
                            className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-1 text-[11.5px] text-muted hover:bg-hover hover:text-fg"
                          >
                            <ExternalLink className="size-3" aria-hidden />
                            <span className="sr-only">
                              {b.external_label || "Open in original system"}
                            </span>
                          </a>
                        )}
                        <button
                          type="button"
                          onClick={() => handleAskUnblock(b)}
                          className="inline-flex items-center gap-1 rounded-md border border-accent/35 bg-accent-soft px-2.5 py-1 text-[11.5px] font-medium text-accent hover:opacity-90"
                        >
                          <Sparkles className="size-3" aria-hidden />
                          Ask / Unblock
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
  );

  const tabCounts = useMemo(() => {
    if (!data) return {} as Record<string, number>;
    const c = data.blocker_summary.by_category;
    return {
      all: data.blocker_summary.total_blockers,
      qc_hold: c.qc_hold ?? 0,
      late_order: c.late_order ?? 0,
      material_po: c.material_po ?? 0,
      waiting_on_people: c.waiting_on_people ?? 0,
      overdue_task: c.overdue_task ?? 0,
    };
  }, [data]);

  if (error && !data) {
    return (
      <div className="rounded-xl border border-border bg-surface p-5">
        <LoadProblem message={error} onRetry={() => void load({ refresh: true })} />
      </div>
    );
  }

  return (
    <div className="space-y-5" data-testid="schedule-productivity-hub">
      {/* Header action bar */}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2 text-[12px] text-muted">
          {data?.as_of && (
            <span className="inline-flex items-center gap-1.5 rounded-md border border-border bg-surface px-2.5 py-1 text-fg">
              <Clock className="size-3.5 text-muted" aria-hidden />
              Measured as of {formatDate(data.as_of)}
            </span>
          )}
          <span className="rounded-md border border-border bg-surface px-2.5 py-1">
            7-day rolling window · pilot records excluded
          </span>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {data?.mc_goals_url && (
            <a
              href={data.mc_goals_url}
              target="_blank"
              rel="noopener noreferrer"
              data-testid="mc-goals-link"
              className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-surface px-3 py-1.5 text-[12px] font-medium text-fg transition-colors hover:bg-hover"
            >
              <TrendingUp className="size-3.5 text-accent" aria-hidden />
              Open MC Goals &amp; Production
              <ExternalLink className="size-3 text-muted" aria-hidden />
            </a>
          )}
          <button
            type="button"
            onClick={() => void load({ refresh: true, nextOffset: 0 })}
            disabled={refreshing || loading}
            className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-surface px-3 py-1.5 text-[12px] font-medium text-fg transition-colors hover:bg-hover disabled:opacity-50"
          >
            <RefreshCw className={`size-3.5 ${refreshing ? "animate-spin" : ""}`} aria-hidden />
            {refreshing ? "Refreshing..." : "Refresh"}
          </button>
        </div>
      </div>

      {/* Top Measured Strip */}
      <section aria-label="Measured throughput and backlog" className="grid gap-3.5 sm:grid-cols-2 xl:grid-cols-4">
        {/* Card 1: Production progress, last 7 days against the 7 before */}
        <article
          data-testid="kpi-throughput"
          className="flex flex-col justify-between rounded-xl border border-border bg-surface p-4"
        >
          <div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[11px] font-semibold tracking-wide text-muted uppercase">
                Production, last 7 days
              </span>
              <Layers className="size-4 text-muted" aria-hidden />
            </div>
            {loading && !data ? (
              <div className="mt-3 h-8 w-32 rounded bg-surface-2" />
            ) : (
              <>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className="text-[24px] font-semibold tracking-tight text-fg tabular-nums">
                    {formatCount(data?.throughput.progress?.runs_done_7d)}
                  </span>
                  <span className="text-[12px] text-muted">fill and pack runs made</span>
                </div>
                <p className="mt-1 text-[12px] text-muted tabular-nums">
                  The 7 days before: {formatCount(data?.throughput.progress?.runs_done_prior_7d)}
                </p>
              </>
            )}
          </div>
          {data && (
            <dl className="mt-3 space-y-1 border-t border-border pt-2.5 text-[11.5px] text-muted tabular-nums">
              <div className="flex items-center justify-between">
                <dt>Bulk batches made</dt>
                <dd className="font-medium text-fg">
                  {formatCount(data.throughput.progress?.batches_made_7d)}{" "}
                  <span className="font-normal text-muted">vs {formatCount(data.throughput.progress?.batches_made_prior_7d)}</span>
                </dd>
              </div>
              <div className="flex items-center justify-between">
                <dt>Orders shipped</dt>
                <dd className="font-medium text-fg">
                  {formatCount(data.throughput.progress?.orders_shipped_7d)}{" "}
                  <span className="font-normal text-muted">vs {formatCount(data.throughput.progress?.orders_shipped_prior_7d)}</span>
                </dd>
              </div>
              <div className="flex items-center justify-between">
                <dt>Supplier receipts</dt>
                <dd className="font-medium text-fg">
                  {formatCount(data.throughput.progress?.receipts_7d)}{" "}
                  <span className="font-normal text-muted">vs {formatCount(data.throughput.progress?.receipts_prior_7d)}</span>
                </dd>
              </div>
            </dl>
          )}
        </article>

        {/* Card 2: Runs this week and batches */}
        <article
          data-testid="kpi-runs"
          className="flex flex-col justify-between rounded-xl border border-border bg-surface p-4"
        >
          <div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[11px] font-semibold tracking-wide text-muted uppercase">Runs this week</span>
              <Clock className="size-4 text-muted" aria-hidden />
            </div>
            {loading && !data ? (
              <div className="mt-3 h-8 w-24 rounded bg-surface-2" />
            ) : data?.run_summary ? (
              <>
                <div className="mt-2 flex items-baseline gap-2">
                  <span className="text-[24px] font-semibold tracking-tight text-fg tabular-nums">
                    {formatCount(data.run_summary.this_week)}
                  </span>
                  <span className="text-[12px] text-muted tabular-nums">
                    {formatCount(data.run_summary.this_week_done)} made so far
                  </span>
                </div>
                <p className="mt-1 text-[12px] tabular-nums">
                  <span className={data.run_summary.this_week_blocked ? "text-late" : "text-muted"}>
                    {formatCount(data.run_summary.this_week_blocked)} blocked
                  </span>
                  <span className="text-muted"> · {formatCount(data.run_summary.this_week_waiting)} waiting · next week {formatCount(data.run_summary.next_week)}</span>
                </p>
              </>
            ) : (
              <p className="mt-2 text-[12px] text-muted">Not measured</p>
            )}
          </div>
          {data && (
            <div className="mt-3 space-y-1 border-t border-border pt-2.5 text-[11.5px] text-muted tabular-nums">
              <div className="flex items-center justify-between">
                <span>Batches planned, not made</span>
                <span className="font-medium text-fg">{formatCount(data.throughput.production.open_batches)}</span>
              </div>
              <div className="flex items-center justify-between">
                <span>Made, waiting on QC release</span>
                <span className={data.throughput.production.active_holds ? "font-medium text-risk" : "font-medium text-fg"}>
                  {formatCount(data.throughput.production.active_holds)}
                </span>
              </div>
            </div>
          )}
        </article>

        {/* Card 3: Customer orders late or at risk */}
        <article
          data-testid="kpi-orders-due"
          className="flex flex-col justify-between rounded-xl border border-border bg-surface p-4"
        >
          <div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[11px] font-semibold tracking-wide text-muted uppercase">
                Customer Orders Late
              </span>
              <Package className="size-4 text-late" aria-hidden />
            </div>
            {loading && !data ? (
              <div className="mt-3 h-8 w-24 rounded bg-surface-2" />
            ) : (
              <>
                <div className="mt-2 flex items-baseline gap-2">
                  <span
                    className="text-[24px] font-semibold tracking-tight text-late tabular-nums"
                    title={data?.open_backlog.late_definition ?? undefined}
                  >
                    {data?.open_backlog.late_active_count == null ? "Not counted" : formatCount(data.open_backlog.late_active_count)}
                  </span>
                  <span className="text-[12px] text-muted tabular-nums">
                    past their required date, {formatCount(data?.open_backlog.due_soon_count)} due in two weeks
                  </span>
                </div>
                <LateLeftOut items={data?.open_backlog.late_left_out} />
                <p className="mt-1 text-[12px] text-muted tabular-nums">
                  {formatCount(data?.open_backlog.to_ship_count)} open with goods to ship ·{" "}
                  {formatCount(data?.open_backlog.active_count)} active
                </p>
              </>
            )}
          </div>
          {data && (
            <div className="mt-3 border-t border-border pt-2.5 text-[11.5px]">
              <div
                data-testid="missing-required-date-note"
                title={data.open_backlog.undated_reason ?? undefined}
                className="flex items-center justify-between rounded-md border border-risk/25 bg-risk-soft px-2 py-1 text-risk tabular-nums"
              >
                <span>Active orders with no ship date</span>
                <strong className="font-semibold">
                  {formatCount(data.open_backlog.undated_active_count)}
                </strong>
              </div>
              <p className="mt-1 text-[11px] text-muted tabular-nums">
                {plural(data.open_backlog.nothing_outstanding_count, "more order")} open in Sage with nothing left to ship.
              </p>
            </div>
          )}
        </article>

        {/* Card 4: Open Backlog (Vince's Currency Order: USD | CAD | Functional CAD) */}
        {(() => {
          const isFinanceRestricted = Boolean(
            data &&
              data.open_backlog.usd_order_count === 0 &&
              data.open_backlog.cad_order_count === 0 &&
              data.open_backlog.missing_value_or_currency_count > 0 &&
              !data.open_backlog.applied_usd_to_cad_rate,
          );
          return (
        <article
          data-testid="kpi-backlog-fx"
          className="flex flex-col justify-between rounded-xl border border-border bg-surface p-4"
        >
          <div>
            <div className="flex items-center justify-between gap-2">
              <span className="text-[11px] font-semibold tracking-wide text-muted uppercase">
                Open Backlog (USD | CAD | Functional)
              </span>
            </div>
            {loading && !data ? (
              <div className="mt-3 h-14 w-full rounded bg-surface-2" />
            ) : isFinanceRestricted && data ? (
              <div className="mt-2 space-y-1 text-[12px] text-muted" data-testid="backlog-finance-restricted">
                <p className="font-medium text-fg">
                  {formatCount(data.open_backlog.open_orders_count)} open orders tracked
                </p>
                <p>Order dollar totals are visible to Finance and Executive readers.</p>
              </div>
            ) : data ? (
              <dl className="mt-2 space-y-1 text-[12px] tabular-nums">
                <div className="flex items-baseline justify-between gap-2">
                  <dt className="whitespace-nowrap text-muted">USD ({data.open_backlog.usd_order_count})</dt>
                  <dd className="whitespace-nowrap font-semibold text-fg">
                    {formatMoney(data.open_backlog.usd_amount, "USD")}
                  </dd>
                </div>
                <div className="flex items-baseline justify-between gap-2">
                  <dt className="whitespace-nowrap text-muted">CAD ({data.open_backlog.cad_order_count})</dt>
                  <dd className="whitespace-nowrap font-semibold text-fg">
                    {formatMoney(data.open_backlog.cad_amount, "CAD")}
                  </dd>
                </div>
                <div className="flex items-baseline justify-between gap-2 border-t border-border pt-1">
                  <dt className="whitespace-nowrap font-medium text-fg">
                    Functional
                  </dt>
                  <dd className="whitespace-nowrap text-[13px] font-semibold text-accent">
                    {formatMoney(
                      data.open_backlog.functional_cad_amount,
                      data.open_backlog.functional_currency,
                    )}
                  </dd>
                </div>
              </dl>
            ) : null}
          </div>
          {data && !isFinanceRestricted && (
            <div className="mt-2.5 border-t border-border pt-2 text-[11px] text-muted tabular-nums">
              {data.open_backlog.applied_usd_to_cad_rate ? (
                <p>
                  FX rate: 1 USD = {formatRate(data.open_backlog.applied_usd_to_cad_rate)} CAD
                  {data.open_backlog.fx_rate_as_of
                    ? ` (Sage ${data.open_backlog.fx_rate_as_of})`
                    : " (Sage)"}
                </p>
              ) : (
                <p className="text-risk">FX rate: not measured</p>
              )}
              {(data.open_backlog.missing_value_or_currency_count > 0 ||
                data.open_backlog.missing_fx_rate_order_count > 0) && (
                <p className="mt-0.5 text-muted">
                  {data.open_backlog.missing_value_or_currency_count > 0
                    ? `${data.open_backlog.missing_value_or_currency_count} unvalued`
                    : ""}
                  {data.open_backlog.missing_value_or_currency_count > 0 &&
                  data.open_backlog.missing_fx_rate_order_count > 0
                    ? " · "
                    : ""}
                  {data.open_backlog.missing_fx_rate_order_count > 0
                    ? `${data.open_backlog.missing_fx_rate_order_count} missing FX rate`
                    : ""}
                </p>
              )}
            </div>
          )}
        </article>
          );
        })()}
      </section>

      {data && (
        <>
          <RunsPanel runs={data.runs ?? []} summary={data.run_summary} onAsk={handleAskRun} />
          <OrdersPanel
            orders={data.orders ?? []}
            total={data.orders_total ?? (data.orders ?? []).length}
            backlog={data.open_backlog}
            onAsk={handleAskOrder}
          />
          <div className="grid gap-5 lg:grid-cols-2">
            <QcHoldsPanel holds={data.qc_holds ?? []} olderCount={data.throughput.production.older_holds} />
            <InboundPanel inbound={data.inbound} />
          </div>
        </>
      )}

      {/* Blockers ranked by impact on what is made and shipped */}
      <section
        aria-label="Blockers ranked by impact"
        className="rounded-xl border border-border bg-surface"
      >
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-3">
          <div data-testid="kpi-blockers">
            <h2 className="flex items-center gap-2 text-[15px] font-semibold text-fg">
              <AlertTriangle className="size-4 text-risk" aria-hidden />
              Blockers ranked by impact
            </h2>
            <p className="text-[12px] text-muted">
              QC holds and late customer orders first, then late supplier orders, then people and tasks;
              production work ahead of the rest, most recent activity first. Each row opens its source record.
            </p>
            {data && (
              <p className="mt-1 text-[12px] text-muted tabular-nums">
                {plural(data.blocker_summary.total_blockers, "active blocker")} · oldest{" "}
                {data.blocker_summary.oldest_blocker_days !== null ? `${data.blocker_summary.oldest_blocker_days}d` : "none"} ·
                median wait{" "}
                {data.blocker_summary.median_wait_days !== null ? `${data.blocker_summary.median_wait_days}d` : "not measured"}
                {data.blocker_summary.production_departments && data.blocker_summary.production_departments.length > 0
                  ? ` · production teams: ${data.blocker_summary.production_departments.join(", ")}`
                  : ""}
                {!data.blocker_summary.matters_measured && (
                  <span className="text-risk"> · Waiting matters: {data.blocker_summary.matters_note || "not measured"}</span>
                )}
              </p>
            )}
          </div>
          <form onSubmit={handleSearchSubmit} className="flex items-center gap-1.5">
            <div className="relative">
              <Search
                className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted"
                aria-hidden
              />
              <input
                type="search"
                value={areaQuery}
                onChange={(e) => setAreaQuery(e.target.value)}
                placeholder="Filter by area, owner, or record"
                aria-label="Filter blockers by area, owner, or record"
                className="h-8 w-56 rounded-lg border border-border bg-bg pr-7 pl-8 text-[12px] text-fg placeholder:text-muted focus:border-accent focus:outline-none sm:w-64"
              />
              {areaQuery && (
                <button
                  type="button"
                  onClick={handleClearArea}
                  aria-label="Clear filter"
                  className="absolute top-1/2 right-2 -translate-y-1/2 text-muted hover:text-fg"
                >
                  <X className="size-3.5" />
                </button>
              )}
            </div>
            <button
              type="submit"
              className="h-8 rounded-lg border border-border bg-bg px-2.5 text-[12px] font-medium text-fg hover:bg-hover"
            >
              Filter
            </button>
          </form>
        </div>

        {/* Filter tabs */}
        <div
          className="flex flex-wrap items-center gap-1.5 border-b border-border bg-bg/50 px-4 py-2.5"
          role="tablist"
          aria-label="Blocker categories"
        >
          {BLOCKER_TABS.map((tab) => {
            const active = category === tab.key;
            const count = tabCounts[tab.key];
            return (
              <button
                key={tab.key}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setCategory(tab.key)}
                className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[12px] font-medium transition-colors ${
                  active
                    ? "border-accent/40 bg-accent-soft text-accent"
                    : "border-border bg-surface text-muted hover:bg-hover hover:text-fg"
                }`}
              >
                <span>{tab.label}</span>
                {typeof count === "number" && (
                  <span className="rounded bg-surface-2 px-1.5 py-0.5 text-[11px] tabular-nums text-fg">
                    {count}
                  </span>
                )}
              </button>
            );
          })}
          {appliedArea && (
            <span className="ml-auto inline-flex items-center gap-1 rounded-md border border-accent/30 bg-accent-soft px-2.5 py-0.5 text-[11.5px] font-medium text-accent">
              Filtered: {appliedArea}
              <button
                type="button"
                onClick={handleClearArea}
                aria-label="Remove area filter"
                className="ml-0.5 hover:opacity-75"
              >
                <X className="size-3" />
              </button>
            </span>
          )}
        </div>

        {/* Table body */}
        <div className="overflow-x-auto">
          {loading && !data ? (
            <div className="space-y-2 p-4">
              <div className="h-10 w-full rounded bg-surface-2" />
              <div className="h-10 w-full rounded bg-surface-2" />
              <div className="h-10 w-full rounded bg-surface-2" />
            </div>
          ) : data && data.blockers.length === 0 ? (
            <div className="p-8 text-center text-[13px] text-muted">
              No active blockers match this filter.
            </div>
          ) : (
            renderBlockerTable(data?.blockers ?? [])
          )}
        </div>

        {data?.has_more && (
          <div className="flex items-center justify-between border-t border-border px-4 py-2.5 text-[12px] text-muted">
            <span className="tabular-nums">
              Showing {data.blockers.length} of {data.total} matching blockers
            </span>
            <button
              type="button"
              onClick={() => void load({ append: true, nextOffset: offset + PAGE_SIZE })}
              className="rounded-lg border border-border bg-bg px-3 py-1 font-medium text-fg hover:bg-hover"
            >
              Load more
            </button>
          </div>
        )}

        {data && (data.blocker_summary.stale_blockers ?? 0) > 0 && (
          <div className="border-t border-border" data-testid="stale-group">
            <button
              type="button"
              aria-expanded={staleOpen}
              onClick={() => setStaleOpen((v) => !v)}
              className="flex w-full items-center justify-between px-4 py-2.5 text-left text-[12.5px] hover:bg-hover/60"
            >
              <span className="font-medium text-fg">
                Stale, maybe close ({formatCount(data.blocker_summary.stale_blockers)})
              </span>
              <span className="text-[11.5px] text-muted">
                No activity in {data.blocker_summary.stale_after_days ?? 60}+ days. Kept, never ranked with live work.
              </span>
            </button>
            {staleOpen && (
              <div className="overflow-x-auto border-t border-border">
                {staleError ? (
                  <div className="p-4">
                    <LoadProblem message={staleError} onRetry={() => void loadStale(0)} />
                  </div>
                ) : !stale ? (
                  <div className="h-10 w-full bg-surface-2" />
                ) : stale.blockers.length === 0 ? (
                  <p className="p-4 text-[12.5px] text-muted">No stale items match this filter.</p>
                ) : (
                  renderBlockerTable(stale.blockers, "stale-row-")
                )}
                {stale && (
                  <div className="flex items-center justify-between border-t border-border px-4 py-2 text-[12px] text-muted tabular-nums">
                    <span>
                      Showing {formatCount(stale.blockers.length)} of {formatCount(stale.total)}
                      {(data.blocker_summary.stale_blockers ?? 0) > stale.total
                        ? `; ${formatCount((data.blocker_summary.stale_blockers ?? 0) - stale.total)} older waiting matters are counted in Assist and not listed here`
                        : ""}
                    </span>
                    {stale.has_more && (
                      <button
                        type="button"
                        onClick={() => void loadStale(stale.blockers.length)}
                        className="rounded-lg border border-border bg-bg px-3 py-1 font-medium text-fg hover:bg-hover"
                      >
                        Load more
                      </button>
                    )}
                  </div>
                )}
              </div>
            )}
          </div>
        )}
      </section>

      {/* Per-Team / Area Productivity Table */}
      <section
        aria-label="Team and area throughput"
        className="rounded-xl border border-border bg-surface"
      >
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-3">
          <div>
            <h2 className="flex items-center gap-2 text-[15px] font-semibold text-fg">
              <Users className="size-4 text-muted" aria-hidden />
              Team &amp; Area Productivity
            </h2>
            <p className="text-[12px] text-muted">
              Measured 7-day throughput and blocker aging by department, Planner board, and Mission Control project. MC Goals &amp; Production stay in Mission Control.
            </p>
          </div>
          {data?.mc_goals_url && (
            <a
              href={data.mc_goals_url}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center gap-1.5 rounded-lg border border-border bg-bg px-3 py-1.5 text-[12px] font-medium text-fg hover:bg-hover"
            >
              Open MC Goals &amp; Production
              <ExternalLink className="size-3 text-muted" aria-hidden />
            </a>
          )}
        </div>

        <div className="overflow-x-auto">
          {data && data.areas.length === 0 ? (
            <div className="p-6 text-center text-[13px] text-muted">
              No measured team or area activity in this window.
            </div>
          ) : (
            <table className="w-full min-w-[700px] border-collapse text-left text-[12.5px]">
              <thead>
                <tr className="border-b border-border bg-bg/40 text-[11px] font-semibold tracking-wide text-muted uppercase">
                  <th className="px-4 py-2.5">Team / Area</th>
                  <th className="px-3 py-2.5">Source</th>
                  <th className="px-3 py-2.5 text-right">Closed (7d)</th>
                  <th className="px-3 py-2.5 text-right">Opened (7d)</th>
                  <th className="px-3 py-2.5 text-right">Open Blockers</th>
                  <th className="px-3 py-2.5 text-right">Oldest Blocker</th>
                  <th className="px-3 py-2.5 text-right">Median Wait</th>
                  <th className="px-4 py-2.5 text-right">Inspect</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-border">
                {(data?.areas ?? []).map((area) => (
                  <tr key={area.area_id} className="transition-colors hover:bg-hover/60">
                    <td className="px-4 py-2.5 font-medium text-fg">{area.area_name}</td>
                    <td className="px-3 py-2.5 text-[11.5px] text-muted">
                      {AREA_KIND_LABEL[area.area_kind]}
                    </td>
                    <td className="px-3 py-2.5 text-right tabular-nums text-fg">
                      {formatCount(area.closed_7d)}
                    </td>
                    <td className="px-3 py-2.5 text-right tabular-nums text-fg">
                      {formatCount(area.opened_7d)}
                    </td>
                    <td className="px-3 py-2.5 text-right tabular-nums">
                      <span
                        className={
                          area.open_blockers > 0
                            ? "font-semibold text-risk"
                            : "text-muted"
                        }
                      >
                        {formatCount(area.open_blockers)}
                      </span>
                    </td>
                    <td className="px-3 py-2.5 text-right tabular-nums text-muted">
                      {area.oldest_blocker_days !== null ? `${area.oldest_blocker_days}d` : "—"}
                    </td>
                    <td className="px-3 py-2.5 text-right tabular-nums text-muted">
                      {area.median_wait_days !== null ? `${area.median_wait_days}d` : "—"}
                    </td>
                    <td className="whitespace-nowrap px-4 py-2.5 text-right">
                      <div className="inline-flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => handleFilterByArea(area.area_name)}
                          className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-1 text-[11.5px] font-medium text-fg hover:bg-hover"
                        >
                          <MessageSquare className="size-3 text-muted" aria-hidden />
                          Blockers
                        </button>
                        {area.open_url && (
                          <a
                            href={area.open_url}
                            target="_blank"
                            rel="noopener noreferrer"
                            className="inline-flex items-center gap-1 rounded-md border border-border bg-bg px-2 py-1 text-[11.5px] text-muted hover:bg-hover hover:text-fg"
                          >
                            <ExternalLink className="size-3" aria-hidden />
                            <span className="sr-only">Open {area.area_name}</span>
                          </a>
                        )}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      </section>

      {/* Transparent Data Notes */}
      {data && (data.data_notes.length > 0 || data.open_backlog.note) && (
        <footer
          aria-label="Measurement notes"
          className="rounded-xl border border-border bg-surface px-4 py-3 text-[12px] text-muted"
        >
          <p className="font-medium text-fg">Measurement Notes</p>
          <ul className="mt-1 list-disc space-y-0.5 pl-4">
            {data.open_backlog.note && <li>{data.open_backlog.note}</li>}
            {data.data_notes.map((note, idx) => (
              <li key={idx}>{note}</li>
            ))}
          </ul>
        </footer>
      )}
    </div>
  );
}
