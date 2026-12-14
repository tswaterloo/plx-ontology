"use client";

import Link from "next/link";
import { Suspense, useMemo, useState } from "react";
import { fastLazy } from "@/lib/fast-lazy";
import { getAssistWorkflows, getAutopilotDrafts, runAssistWorkflow } from "@/lib/api";
import { viewingAs } from "@/lib/view-as";
import { cleanLeadingHandle, formatPersonName } from "@/lib/format";
import { cellText, colLabel } from "@/components/answer-format";
import {
  applyChartKindOverride,
  compatibleChartKinds,
  rowsToDrawnChart,
  type TileChartKind,
} from "@/components/insights/bento-layout";
import type { InsightInfo, InsightResult } from "@/lib/types";
import { ago, at, useLoad } from "../(main)/live";
import { isEmptyPreparedShell, itemTitle } from "../_core/data";
import { HEAD_TITLE_CLASS, type HomeChartKind, type Mod } from "./home-modules";
import { useW, Who } from "./shell";

const ChartView = fastLazy(
  () => import("@/components/charts/chart-view").then((m) => m.ChartView),
  () => <div className="h-[240px] rounded-[12px] bg-[var(--w-well)]" />,
);

const HOME_CHART_OPTIONS: readonly { kind: HomeChartKind; label: string }[] = [
  { kind: "table", label: "Table" },
  { kind: "bar", label: "Bar" },
  { kind: "horizontal_bar", label: "H-Bar" },
  { kind: "line", label: "Line" },
  { kind: "area", label: "Area" },
  { kind: "pie", label: "Pie" },
  { kind: "kpi", label: "KPI" },
];

const HOME_PIE_PALETTE = [
  "#2B6CB0", "#2F855A", "#C05621", "#B7791F", "#C53030", "#2C7A7B", "#6B8E23",
  "#4A5568", "#2B4C7E", "#8B5E3C",
];

function capPieChart<T extends { kind: string; labels: string[]; series: { values: (number | null)[] }[] }>(
  chart: T | null,
  maxSlices = 6,
): T | null {
  if (!chart || (chart.kind !== "pie" && chart.kind !== "donut")) return chart;
  if (chart.labels.length <= maxSlices + 1 || !chart.series.length) return chart;
  const primary = chart.series[0];
  const entries = chart.labels
    .map((label, idx) => {
      const v = primary.values[idx];
      return { label, value: typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0 };
    })
    .filter((e) => e.value > 0)
    .sort((a, b) => b.value - a.value);
  if (entries.length <= maxSlices + 1) return chart;
  const top = entries.slice(0, maxSlices);
  const restSum = entries.slice(maxSlices).reduce((sum, e) => sum + e.value, 0);
  const nextLabels = restSum > 0 ? [...top.map((e) => e.label), "Other"] : top.map((e) => e.label);
  const nextValues = restSum > 0 ? [...top.map((e) => e.value), restSum] : top.map((e) => e.value);
  return {
    ...chart,
    labels: nextLabels,
    series: [{ ...primary, values: nextValues }],
  };
}

export function HomePieChart({ chart }: { chart: { labels: string[]; series: { values: (number | null)[] }[] } }) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const values = (chart.series[0]?.values ?? []).map((v) => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0));
  const total = values.reduce((a, b) => a + b, 0);
  if (total <= 0 || chart.labels.length === 0) return null;
  const hasFractional = values.some((v) => Math.round((v / total) * 1000) % 10 !== 0);
  const fmtPct = (v: number) => `${((v / total) * 100).toFixed(hasFractional ? 1 : 0)}%`;
  const fmtVal = (v: number) => new Intl.NumberFormat("en-CA", { maximumFractionDigits: 1 }).format(v);
  const cx = 104;
  const cy = 104;
  const r = 92;
  let angle = -Math.PI / 2;
  const slices = chart.labels.map((label, i) => {
    const val = values[i] ?? 0;
    const sweep = (val / total) * Math.PI * 2;
    const start = angle;
    const end = angle + sweep;
    angle = end;
    const x1 = cx + r * Math.cos(start);
    const y1 = cy + r * Math.sin(start);
    const x2 = cx + r * Math.cos(end);
    const y2 = cy + r * Math.sin(end);
    const large = sweep > Math.PI ? 1 : 0;
    const d = sweep >= Math.PI * 1.999
      ? `M ${cx} ${cy - r} A ${r} ${r} 0 1 1 ${cx - 0.01} ${cy - r} Z`
      : `M ${cx} ${cy} L ${x1.toFixed(2)} ${y1.toFixed(2)} A ${r} ${r} 0 ${large} 1 ${x2.toFixed(2)} ${y2.toFixed(2)} Z`;
    return { label, val, d, color: HOME_PIE_PALETTE[i % HOME_PIE_PALETTE.length] };
  });
  return (
    <div className="flex flex-col items-center gap-4 py-2 sm:flex-row sm:items-center sm:gap-6" data-testid="home-pie-chart">
      <svg viewBox="0 0 208 208" className="size-[196px] shrink-0" role="img" aria-label="Pie chart">
        {slices.map((s, i) => (
          <path
            key={`${s.label}-${i}`}
            d={s.d}
            fill={s.color}
            stroke="#ffffff"
            strokeWidth={1.75}
            opacity={hoverIdx !== null && hoverIdx !== i ? 0.45 : 1}
            className="transition-opacity duration-150"
            onMouseEnter={() => setHoverIdx(i)}
            onMouseLeave={() => setHoverIdx(null)}
          >
            <title>{`${s.label}: ${fmtPct(s.val)} · ${fmtVal(s.val)}`}</title>
          </path>
        ))}
      </svg>
      <ul className="w-full min-w-0 flex-1 space-y-1.5 text-[13px]">
        {slices.map((s, i) => (
          <li
            key={`${s.label}-${i}`}
            onMouseEnter={() => setHoverIdx(i)}
            onMouseLeave={() => setHoverIdx(null)}
            className={`flex items-center justify-between gap-3 rounded-md px-1.5 py-0.5 transition-opacity duration-150 ${hoverIdx !== null && hoverIdx !== i ? "opacity-50" : ""}`}
          >
            <span className="flex min-w-0 items-center gap-2">
              <span className="size-2.5 shrink-0 rounded-[3px]" style={{ backgroundColor: s.color }} aria-hidden />
              <span className="truncate text-[var(--w-ink)]" title={s.label}>{s.label}</span>
            </span>
            <span className="num shrink-0 whitespace-nowrap text-[var(--w-ink-2)]">
              {fmtPct(s.val)} · {fmtVal(s.val)}
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

export function HomeChartPicker({
  modKey,
  item,
  data,
  mode,
  resolvedId,
  value,
  onChange,
}: {
  modKey: string;
  item: InsightInfo | null;
  data: InsightResult | null | undefined;
  mode: "kpi" | "list";
  resolvedId?: string;
  value: HomeChartKind;
  onChange: (next: HomeChartKind) => void;
}) {
  const options = useMemo(() => {
    const drawn = item && data ? rowsToDrawnChart(item, data) : null;
    if (mode === "kpi") {
      if (!drawn && !data?.rows?.length) return HOME_CHART_OPTIONS.filter((o) => o.kind === "kpi");
      const compat = new Set<string>(compatibleChartKinds(drawn, data).map((c) => c.kind));
      compat.add("kpi");
      compat.add("table");
      return HOME_CHART_OPTIONS.filter((o) => compat.has(o.kind));
    }
    if (!drawn) return HOME_CHART_OPTIONS.filter((o) => o.kind === "table");
    const compat = new Set<string>(compatibleChartKinds(drawn, data).map((c) => c.kind));
    compat.add("table");
    const xName = (drawn.x ?? "").trim();
    const isTimeAxis =
      /(^|_)(date|day|week|month|quarter|year|period)s?$/i.test(xName) ||
      (drawn.labels.length >= 2 && drawn.labels.every((l) => /^\d{4}-\d{2}|^(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b/i.test(l.trim())));
    if (!isTimeAxis) {
      compat.delete("line");
      compat.delete("area");
      const firstSeries = (drawn.series[0]?.name ?? "").toLowerCase();
      const nonAdditiveMetric = /(?:days?|late|waiting|overdue|lead_time|age|hours?|rate|pct|percent|avg|median)/i.test(firstSeries);
      if (nonAdditiveMetric || drawn.labels.length > 8 || resolvedId === "customers_waiting") {
        compat.delete("pie");
      }
    }
    return HOME_CHART_OPTIONS.filter((o) => compat.has(o.kind));
  }, [item, data, mode, resolvedId]);

  if (options.length <= 1) return null;
  return (
    <label className="inline-flex items-center gap-1 text-[11.5px] font-medium text-[var(--w-ink-3)]">
      <span>View</span>
      <select
        aria-label="Switch view"
        data-testid={`home-chart-select-${modKey}`}
        value={value}
        onChange={(e) => onChange(e.target.value as HomeChartKind)}
        className="h-6 rounded-md border border-[var(--w-line)] bg-[var(--w-well)] px-1.5 text-[11.5px] font-medium text-[var(--w-ink-2)] outline-none transition-colors hover:border-[var(--w-line-2)] hover:text-[var(--w-ink)]"
      >
        {options.map((opt) => (
          <option key={opt.kind} value={opt.kind}>{opt.label}</option>
        ))}
      </select>
    </label>
  );
}

export function HomeChartBody({
  item,
  data,
  chartKind,
  fallbackTable = true,
}: {
  item: InsightInfo;
  data: InsightResult;
  chartKind: HomeChartKind;
  fallbackTable?: boolean;
}) {
  const shownChart = useMemo(() => {
    if (chartKind === "table" || chartKind === "kpi") return null;
    const drawn = rowsToDrawnChart(item, data);
    return drawn ? capPieChart(applyChartKindOverride(drawn, chartKind as TileChartKind)) : null;
  }, [item, data, chartKind]);

  const cols = data.columns ?? [];
  const rows = data.rows ?? [];

  return (
    <div key={chartKind} className="chart-view-swap">
      {shownChart ? (
        shownChart.kind === "pie" || shownChart.kind === "donut" ? (
          <HomePieChart chart={shownChart} />
        ) : (
          <Suspense fallback={<div className="h-[240px] rounded-[12px] bg-[var(--w-well)]" />}>
            <ChartView chart={shownChart} />
          </Suspense>
        )
      ) : fallbackTable && rows.length > 0 ? (
        <div className="chart-table-enter max-h-[240px] overflow-auto">
          <table className="w-full text-[13.5px]">
            <thead>
              <tr className="border-b border-[var(--w-line)] text-left">
                {cols.slice(0, 4).map((c, j) => <th key={c} className={`pb-1.5 text-[12px] font-medium text-[var(--w-ink-3)] ${j ? "pl-3 text-right" : ""}`}>{colLabel(c)}</th>)}
              </tr>
            </thead>
            <tbody>
              {rows.slice(0, 7).map((row, ri) => (
                <tr key={ri} className="border-b border-[var(--w-line)] transition-colors hover:bg-[var(--w-hover)] last:border-0">
                  {cols.slice(0, 4).map((c, j) => <td key={c} className={`py-1.5 ${j ? "num pl-3 text-right whitespace-nowrap" : "max-w-0 truncate font-medium"}`}>{row[j] == null ? "–" : cellText(String(row[j]))}</td>)}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="text-[14px] text-[var(--w-ink-2)]">No data available for this view.</p>
      )}
    </div>
  );
}

export function AssistViewMod({ m }: { m: Mod }) {
  const items = useLoad((s) => (viewingAs() ? (Promise.resolve({ items: [] }) as ReturnType<typeof getAutopilotDrafts>) : getAutopilotDrafts(s)));
  const v = (m.view ?? {}) as { q?: string; sources?: string[]; ages?: string[] };
  const age = (iso: string | null | undefined) => { const hh = iso ? (Date.now() - new Date(iso).getTime()) / 36e5 : 1e9; return hh < 24 ? "Today" : hh < 168 ? "This week" : "Older"; };
  const rows = (items.data?.items ?? []).filter((i) => {
    if (isEmptyPreparedShell(i)) return false;
    const src = i.channel === "teams" ? "teams" : i.channel === "system" ? "system" : "mail";
    const text = `${itemTitle(i)} ${i.subject} ${i.summary ?? ""} ${i.sender}`.toLowerCase();
    return (!v.q || text.includes(String(v.q).toLowerCase())) && (!v.sources?.length || v.sources.includes(src)) && (!v.ages?.length || v.ages.includes(age(i.created_at)));
  });
  return (
    <div>
      <div className="mb-2.5 flex items-center justify-between gap-2">
        <h2 className="t-sec flex min-w-0 items-center gap-2" data-tone="assist"><span className={HEAD_TITLE_CLASS} title={m.title || "Assist view"}>{m.title || "Assist view"}</span></h2>
        <Link href="/assist?tab=tasks" prefetch={false} className="more-link shrink-0">Open in Assist</Link>
      </div>
      {items.loading && <div className="space-y-2">{[0, 1, 2].map((k) => <div key={k} className="h-9 rounded-[10px] bg-[var(--w-well)]" />)}</div>}
      {!items.loading && rows.length === 0 && <p className="text-[14px] text-[var(--w-ink-2)]">Nothing in this view right now.</p>}
      <ul className="divide-y divide-[var(--w-line)]">
        {rows.slice(0, m.size === "s" ? 5 : 8).map((i) => (
          <li key={i.item_id}><Link href={`/assist?item=${encodeURIComponent(i.item_id)}`} prefetch={false} className="row -mx-2 flex items-center gap-3 px-2 py-2"><Who name={i.sender} channel={i.channel === "teams" ? "teams" : i.channel === "system" ? "system" : "mail"} /><span className="min-w-0 flex-1"><span className="row-title">{cleanLeadingHandle(itemTitle(i)) || itemTitle(i)}</span><span className="row-sub">{formatPersonName(i.sender)}</span></span><span className="t-meta num shrink-0">{ago(i.created_at)}</span></Link></li>
        ))}
      </ul>
      {rows.length > 0 && <p className="mt-2 text-[13px] text-[var(--w-ink-3)]">{rows.length} in this view</p>}
    </div>
  );
}

export function WorkflowMod({ m }: { m: Mod }) {
  const { tell } = useW();
  const wf = useLoad((s) => (viewingAs() ? (Promise.resolve({ status: "ok", reason: "", workflows: [], templates: [], routines: [] }) as ReturnType<typeof getAssistWorkflows>) : getAssistWorkflows(s)));
  const w = wf.data?.workflows?.find((x) => x.workflow_id === m.workflow) ?? null;
  const [busy, setBusy] = useState(false);
  const modeLabel = w ? (w.status === "paused" || w.autonomy_mode === "off" ? "Off" : "Confirm") : "";
  return (
    <div>
      <div className="mb-2.5 flex items-center justify-between gap-2">
        <h2 className="t-sec flex min-w-0 items-center gap-2" data-tone="assist"><span className={HEAD_TITLE_CLASS} title={w?.name || m.title || "Custom switch"}>{w?.name || m.title || "Custom switch"}</span></h2>
        <Link href="/assist?tab=switches" prefetch={false} className="more-link shrink-0">Manage switches</Link>
      </div>
      {wf.loading && <div className="h-16 rounded-[10px] bg-[var(--w-well)]" />}
      {!wf.loading && !w && (
        <div className="space-y-2 text-[14px] text-[var(--w-ink-2)]">
          <p>No routine picked yet. Pick one of your routines with Add to Home, or make one in Assist.</p>
          <Link href="/assist?tab=workflows" prefetch={false} className="more-link inline-block">Make a routine in Assist</Link>
        </div>
      )}
      {w && (
        <>
          <div className="flex flex-wrap items-center gap-2 text-[13px] text-[var(--w-ink-2)]">
            <span className="rounded-md border border-[var(--w-line)] bg-[var(--w-well)] px-2 py-0.5 text-[11.5px] font-medium text-[var(--w-ink)]">{modeLabel}</span>
            <span>{w.status === "active" ? (w.next_run_at ? `Next run ${at(w.next_run_at)}` : w.trigger_summary) : w.status === "paused" ? "Paused" : "Stopped"}</span>
          </div>
          <ul className="mt-2 divide-y divide-[var(--w-line)]">
            {(w.runs ?? []).slice(0, 3).map((r) => <li key={r.job_id} className="flex items-center justify-between gap-3 py-2 text-[14px]"><span className="row-title">{r.kind === "run_now" ? "Run by hand" : r.trigger_note || "Fired on its trigger"}</span><Link href={`/assist?job=${r.job_id}`} prefetch={false} className="more-link shrink-0">{at(r.triggered_at)}</Link></li>)}
            {(w.runs ?? []).length === 0 && <li className="py-2 text-[14px] text-[var(--w-ink-3)]">No runs yet.</li>}
          </ul>
          <button type="button" className="btn btn-sm mt-3" disabled={busy} onClick={async () => { setBusy(true); try { await runAssistWorkflow(w.workflow_id); tell({ text: "Running now. Its work lands in Assist for you to approve; nothing is sent." }); wf.retry(); } catch { tell({ text: "It could not start just now." }); } finally { setBusy(false); } }}>Run now</button>
        </>
      )}
    </div>
  );
}
