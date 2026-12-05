"use client";

// The one chart renderer: every kind of the chart spec (operator_api/charts.py) drawn as
// plain SVG (tables and KPI tiles as HTML) from the values the server drew from a query's
// rows. Hover shows exact values; colours come from one palette for light and dark.

import { useEffect, useId, useRef, useState, type CSSProperties, type ReactNode } from "react";
import { displayNames } from "@/lib/plain-working";
import type { Answer } from "@/lib/types";
import { cn } from "@/lib/cn";
import {
  INK, MOVE, THRESHOLD, clip, colour, conversion, extent, formatTooltipValue, full, human, inkForHex, inkOn, ramp, short, thresholdColour, ticks, waterfall, type Theme,
  dateLabel, axisLabels,
} from "./scale";

export type AskChart = NonNullable<Answer["charts"]>[number];
export interface ChartReference {
  value: number;
  label?: string;
  semantic?: boolean;
  /** The range a reading should be in (a limit or spec the answer states): drawn as a band,
   * and each point outside it is marked. */
  low?: number | null;
  high?: number | null;
}
export interface ChartPointSelection {
  label: string;
  value?: number | null;
  formatted?: string;
  series?: string;
}
type Series = AskChart["series"][number];
type Tip = { x: number; y: number; title: string; rows: { colour?: string; name: string; value: string }[] } | null;

const PCT_NAME = /(?:^|_)(?:pct|percent|percentage|rate|score|sla|attainment|on_time)(?:$|_)/i;

/** Infer a default 80% target reference for single-series 0..100 percentage/score bar charts when none is passed. */
function resolveReference(
  chart: AskChart,
  left: Series[],
  stacked: boolean,
  reference?: ChartReference,
  threshold?: number,
): ChartReference | undefined {
  if (reference) return reference;
  if (threshold !== undefined && Number.isFinite(threshold)) {
    return { value: threshold, label: short(threshold), semantic: true };
  }
  if (stacked || left.length !== 1 || chart.kind !== "bar") return undefined;
  const s = left[0];
  if (!PCT_NAME.test(s.name)) return undefined;
  const vals = s.values.filter((v): v is number => v !== null && v !== undefined);
  if (vals.length < 2) return undefined;
  const max = Math.max(...vals);
  const min = Math.min(...vals);
  if (min >= 0 && max > 1 && max <= 100) {
    return { value: 80, label: "80%", semantic: true };
  }
  return undefined;
}

/** Readings against a stated range (a reference with ``low``/``high``): the value axis spans
 * the readings and the range, not from zero (4.12 beside 4.39 is a reading, not a quantity). */
function readingsRange(chart: AskChart, reference?: ChartReference): [number, number] | undefined {
  if (chart.kind !== "line" || !reference || (reference.low == null && reference.high == null)) return undefined;
  const vals = chart.series.flatMap((s) => s.values).filter((v): v is number => typeof v === "number" && Number.isFinite(v));
  const all = [...vals, reference.value, ...(reference.low != null ? [reference.low] : []), ...(reference.high != null ? [reference.high] : [])];
  if (all.length === 0) return undefined;
  const lo = Math.min(...all), hi = Math.max(...all);
  const pad = (hi - lo || Math.abs(hi) || 1) * 0.06;
  return [lo - pad, hi + pad];
}

/** A value label with the decimals its series uses ("4.00" beside "4.12", never "4"), for
 * values under 1,000; larger ones as ``short`` (12k). */
export function sameDecimals(v: number, values: readonly (number | null | undefined)[]): string {
  if (!Number.isFinite(v) || Math.abs(v) >= 1000) return short(v);
  const dp = Math.min(2, Math.max(0, ...values.map((x) => (typeof x === "number" && Number.isFinite(x) && Math.abs(x) < 1000 ? (String(Number(x.toFixed(2))).split(".")[1] ?? "").length : 0))));
  return dp > 0 ? v.toFixed(dp) : short(v);
}

const FONT = "var(--font-sans), Inter, 'Segoe UI', Helvetica, Arial, sans-serif";
const W = 640;
const H = 290;
// the longest slanted x label shown whole (a person's name without colliding)
const TILT_CHARS = 22;

function staggerStyle(index: number, stepMs = 20, maxMs = 340): CSSProperties {
  return { "--chart-delay": `${Math.min(Math.round(index * stepMs), maxMs)}ms` } as CSSProperties;
}

export function useChartTheme(): Theme {
  return "light";
}

/** The hover box: exact values at the point under the pointer, gliding on GPU-composited transform. */
function Tooltip({ tip }: { tip: Tip; theme: Theme }) {
  if (!tip) return null;
  const dx = Math.max(0, Math.round(tip.x - 8));
  const dy = Math.max(0, Math.round(tip.y - 4));
  return (
    <div
      role="tooltip"
      className="chart-tooltip pointer-events-none absolute z-10 min-w-[152px] max-w-[280px] rounded-lg border border-border-strong bg-raised px-3 py-2 text-[12px] text-fg shadow-lg backdrop-blur-md tabular-nums"
      style={{ left: 8, top: 4, transform: `translate3d(${dx}px, ${dy}px, 0)` }}
    >
      <div className="mb-1 font-medium text-fg">{tip.title}</div>
      {tip.rows.map((r, i) => (
        <div key={i} className="flex items-center gap-2 py-0.5 tabular-nums">
          {r.colour && (
            <svg width={8} height={8} className="shrink-0" aria-hidden>
              <rect width={8} height={8} rx={2.5} fill={r.colour} />
            </svg>
          )}
          <span className="flex-1 truncate text-muted">{r.name}</span>
          <span className="font-medium text-fg">{r.value}</span>
        </div>
      ))}
    </div>
  );
}

/** Pointer position inside the chart's box, clamped so tooltips never clip at card or viewport edges. */
function useTip() {
  const box = useRef<HTMLDivElement>(null);
  const [tip, setTip] = useState<Tip>(null);
  const show = (e: React.MouseEvent, title: string, rows: NonNullable<Tip>["rows"]) => {
    const r = box.current?.getBoundingClientRect();
    if (!r) return;
    const px = e.clientX - r.left;
    const py = e.clientY - r.top;
    const longestRow = Math.max(
      title.length,
      ...rows.map((row) => row.name.length + row.value.length + 3),
    );
    const estW = Math.min(280, Math.max(168, Math.round(longestRow * 6.8 + 36)));
    const estH = Math.min(260, 38 + rows.length * 22);
    const rawX = px + 14 + estW > r.width - 8 ? px - estW - 12 : px + 14;
    const clampedX = Math.max(8, Math.min(rawX, Math.max(8, r.width - estW - 8)));
    const rawY = py - 10 + estH > r.height - 6 ? py - estH - 8 : py - 10;
    const clampedY = Math.max(4, Math.min(rawY, Math.max(4, r.height - estH - 6)));
    setTip({ x: clampedX, y: clampedY, title, rows });
  };
  return { box, tip, show, hide: () => setTip(null) };
}

function Svg({ chart, width = W, height = H, children }: { chart: AskChart; width?: number; height?: number; children: ReactNode }) {
  return (
    <svg
      width={width}
      viewBox={`0 0 ${width} ${height}`}
      className="h-auto max-w-full"
      role="img"
      aria-label={chart.title}
      fontFamily={FONT}
      data-chart-svg=""
      data-horizontal={(chart as { spec?: { horizontal?: boolean } }).spec?.horizontal ? "" : undefined}
      data-expand-y={height > H ? "" : undefined}
    >
      {children}
    </svg>
  );
}

// ---------------------------------------------------------------------- cartesian

type Plot = {
  chart: AskChart;
  labels: string[];
  series: Series[];
  theme: Theme;
  width?: number;
  height?: number;
  range?: [number, number];
  compact?: boolean;
  reference?: ChartReference;
  threshold?: number;
  /** the caller states why the largest bar is marked ("Highest: ..."); else no bar is marked */
  peakExplained?: boolean;
  onTip: ReturnType<typeof useTip>;
  onPointClick?: (point: ChartPointSelection) => void;
};

function Cartesian({ chart, labels: given0, series, theme, width = W, height: given = H, range, compact, reference, threshold, peakExplained = false, onTip, onPointClick }: Plot) {
  const uid = useId().replace(/:/g, "");
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const ink = INK[theme];
  const labels = axisLabels(given0);
  const spec = chart.spec ?? undefined;
  const kind = chart.kind;
  const stacked = !!spec?.stacked;
  const horizontal = !!spec?.horizontal && kind !== "line" && kind !== "area" && kind !== "combo" && kind !== "waterfall";
  const left = series.filter((s) => s.axis !== "right");
  const right = series.filter((s) => s.axis === "right");
  const refLine = resolveReference(chart, left, stacked, reference, threshold);
  const waterfallValues = kind === "waterfall"
    ? labels.map((_, i) => left[0]?.values[i] ?? null)
    : null;
  const steps = waterfallValues ? waterfall(waterfallValues) : null;
  const names = steps ? [...labels, "Total"] : labels;
  const n = Math.max(1, names.length);
  const [rawLo, rawHi] = range ?? (steps ? [Math.min(0, ...steps.map((s) => Math.min(s.from, s.to))), Math.max(0, ...steps.map((s) => Math.max(s.from, s.to)))] : extent(left, stacked || (kind === "area" && stacked)));
  const edges = [refLine?.value, refLine?.low, refLine?.high].filter((x): x is number => typeof x === "number" && Number.isFinite(x));
  const lo0 = edges.length ? Math.min(rawLo, ...edges) : rawLo;
  const hi0 = edges.length ? Math.max(rawHi, ...edges) : rawHi;
  const outside = (v: number) =>
    (typeof refLine?.low === "number" && v < refLine.low) || (typeof refLine?.high === "number" && v > refLine.high);
  const hasVerticalBarLabels = !horizontal && !compact && !steps && !stacked && kind !== "line" && kind !== "area" && left.length === 1 && n <= 16;
  const hasHorizontalBarLabels = horizontal && !compact && !steps && !stacked && left.length === 1 && n <= 16;
  const maxHorizontalLabelChars = hasHorizontalBarLabels
    ? Math.max(
        3,
        ...(left[0]?.values ?? [])
          .filter((v): v is number => typeof v === "number" && Number.isFinite(v) && v >= 0)
          .map((v) => short(v).length),
      )
    : 0;
  const hiForTicks = hasVerticalBarLabels && !range && hi0 > 0 ? hi0 * 1.18 : hi0;
  const axis = ticks(lo0, hiForTicks, compact ? 3 : 5);
  const [lo, hi] = [axis[0], axis[axis.length - 1]];
  const longest = Math.max(0, ...names.map((l) => l.length));
  const padT = hasVerticalBarLabels ? 22 : 10;
  const padR = right.length
    ? 46
    : hasHorizontalBarLabels
      ? Math.max(52, Math.ceil(maxHorizontalLabelChars * 7.5 + 16))
      : horizontal
        ? 36
        : 16;
  const maxYTickChars = Math.max(0, ...axis.map((t) => short(t).length));
  const minPadL = Math.max(compact ? 38 : 54, Math.ceil(12 + maxYTickChars * (compact ? 6.2 : 6.8)));
  const hCharPx = compact ? 7.4 : 8.2;
  const rawHPadL = Math.max(compact ? 92 : 124, Math.ceil(28 + longest * hCharPx));
  const maxHPadL = Math.max(compact ? 104 : 138, Math.min(Math.floor(width * 0.46), width - padR - 130));
  let padL = horizontal ? Math.min(rawHPadL, maxHPadL) : minPadL;
  const hLabelChars = horizontal ? Math.max(10, Math.floor((padL - 24) / hCharPx)) : 24;
  // month axes ("May 2026") read flat as "May '26", thinned to fit; slanting 12 of them in a half-width
  // tile left ~7 px crowded labels (12-01 walk)
  const monthAxis = n > 1 && names.every((l) => /^[A-Z][a-z]{2}\s+20\d{2}$/.test(l ?? ""));
  // a period still in progress (the server's open_period) or started before the window (first_period)
  // holds part of a period, so it reads lower than a whole one: drawn apart (dashed, hollow, faded)
  // rather than as a fall
  const partial = new Set<number>();
  const partialSaid = [chart.open_period, chart.first_period]
    .filter((x): x is string => typeof x === "string" && x !== "").map((x) => dateLabel(x));
  if (partialSaid.length > 0 && n > 1) given0.forEach((l, i) => { if (partialSaid.includes(dateLabel(l))) partial.add(i); });
  const rotate = !horizontal && !monthAxis && (n > 8 || longest * n * 6.4 > Math.max(160, width - padL - padR - 12));
  // a slanted label reads whole up to tilt chars (supplier/person names without clipping); bottom
  // and left margins are cleanly bounded so dense 25-row vertical bar charts never blow up height
  // or trigger scrollbar/ResizeObserver feedback loops.
  const tilt = compact ? 16 : 24;
  const charPx = compact ? 6.6 : 7.2;
  const slant = Math.min(longest, tilt) * charPx * Math.SQRT1_2;
  if (rotate && !horizontal) {
    for (let i = 0; i < n; i++) {
      const reach = Math.min((names[i] ?? "").length, tilt) * charPx * Math.SQRT1_2 + 6;
      const frac = (i + 0.5) / n;
      if (frac < 0.9) {
        const need = (10 + reach - (width - padR) * frac) / (1 - frac);
        if (need > padL) padL = Math.ceil(need);
      }
    }
    padL = Math.min(padL, Math.floor(width * 0.36));
  }
  const padB = horizontal ? 26 : rotate ? Math.ceil(Math.min(slant, compact ? 84 : 112) + 24) : 26;
  const pw = Math.max(40, width - padL - padR);
  // the slanted names take bounded room below the plot so tall rotated labels stay compact
  const extraH = rotate ? Math.min(compact ? 56 : 80, Math.max(0, padB - (compact ? 40 : 56))) : 0;
  const height = given + extraH;
  const ph = Math.max(40, height - padB - padT);
  const along = horizontal ? ph : pw;
  const across = horizontal ? pw : ph;
  const band = along / n;
  const pos = (v: number) => ((v - lo) / (hi - lo || 1)) * across;
  const at = (v: number) => padT + ph - pos(v);
  const zero = pos(Math.min(Math.max(0, lo), hi));
  // slanted labels need ~16-18 px apart along the axis; horizontal ticks thin cleanly by label width
  const compactTickChars = Math.min(longest, compact ? 10 : 18);
  const every = Math.max(
    1,
    monthAxis && !horizontal
      ? Math.ceil((7 * (compact ? 6.2 : 6.8) + 10) / Math.max(1, band))
      : rotate
      ? Math.ceil((compact ? 15 : 18) / Math.max(1, band))
      : horizontal
        ? Math.ceil(13 / Math.max(1, band))
        : Math.max(
            Math.ceil(n / (compact ? 6 : 16)),
            Math.ceil((Math.min(compactTickChars, 9) * 6.4 + 10) / Math.max(1, band)),
          ),
  );
  const rAxis = right.length ? ticks(...extent(right), compact ? 3 : 5) : null;
  const rpos = (v: number) => (rAxis ? ((v - rAxis[0]) / (rAxis[rAxis.length - 1] - rAxis[0] || 1)) * ph : 0);

  const rect = (i: number, a: number, b: number, fill: string, slot = 0, slots = 1, key = "") => {
    // thicker, punchier Genie-grade bars while keeping a single bar from becoming a slab
    const inner = kind === "histogram" ? band * 0.98 : Math.min(band * 0.80, 56 * slots);
    const t = inner / slots;
    const start = band * i + (band - inner) / 2 + t * slot;
    const [p, q] = [pos(Math.min(a, b)), pos(Math.max(a, b))];
    // crisp 4px radius on plain bars; stacked and histogram stay square
    const square = stacked || kind === "histogram";
    const active = hoverIdx === i;
    const isPartial = !steps && partial.has(i);
    const fillOpacity = hoverIdx !== null && !active ? 0.42 : isPartial ? 0.4 : 1;
    // a period still under way is a lighter bar (12-05 owner: never read as a fall); its words are in the notes
    const partialLine = {};
    const delay = staggerStyle(i + slot * 0.5, 20, 340);
    return horizontal ? (
      <rect
        key={key}
        className="chart-bar-h transition-opacity duration-150"
        data-active={active ? "true" : undefined}
        style={delay}
        rx={square ? undefined : 4}
        ry={square ? undefined : 4}
        x={padL + p}
        y={padT + start}
        width={Math.max(q - p, 0.5)}
        height={Math.max(t - (slots > 1 ? 1 : 0), 2)}
        fill={fill}
        fillOpacity={fillOpacity}
        {...partialLine}
      />
    ) : (
      <rect
        key={key}
        className="chart-bar transition-opacity duration-150"
        data-active={active ? "true" : undefined}
        style={delay}
        rx={square ? undefined : 4}
        ry={square ? undefined : 4}
        x={padL + start}
        y={padT + ph - q}
        width={Math.max(t - (slots > 1 ? 1 : 0), 2)}
        height={Math.max(q - p, 0.5)}
        fill={fill}
        fillOpacity={fillOpacity}
        {...partialLine}
      />
    );
  };

  const defs: ReactNode[] = [];
  const marks: ReactNode[] = [];
  if (steps) {
    const move = MOVE[theme];
    steps.forEach((s, i) => {
      marks.push(rect(i, s.from, s.to, s.total ? move.total : s.to >= s.from ? move.up : move.down, 0, 1, `w${i}`));
      if (i < steps.length - 1) {
        const y = padT + ph - pos(s.to);
        marks.push(<line key={`c${i}`} x1={padL + band * (i + 0.88)} x2={padL + band * (i + 1.12)} y1={y} y2={y} stroke={ink.axis} strokeWidth={1} />);
      }
    });
  } else if (kind === "line" || kind === "area") {
    const base = new Array(names.length).fill(0);
    left.forEach((s, si) => {
      const c = colour(si, theme);
      type LinePt = { i: number; x: number; y: number; y0: number; v: number };
      const segments: LinePt[][] = [];
      let currentSeg: LinePt[] = [];
      const allPts: LinePt[] = [];
      const limit = Math.min(s.values.length, names.length);
      for (let i = 0; i < limit; i++) {
        const v = s.values[i];
        if (typeof v !== "number" || !Number.isFinite(v)) {
          if (currentSeg.length > 0) {
            segments.push(currentSeg);
            currentSeg = [];
          }
          continue;
        }
        const top = stacked ? base[i] + v : v;
        const bottom = stacked ? base[i] : Math.min(Math.max(0, lo), hi);
        if (stacked) base[i] += v;
        const pt: LinePt = { i, x: padL + band * (i + 0.5), y: padT + ph - pos(top), y0: padT + ph - pos(bottom), v };
        currentSeg.push(pt);
        allPts.push(pt);
      }
      if (currentSeg.length > 0) segments.push(currentSeg);

      // a partial period (one still under way, or begun before the window) is never joined to the
      // trend: a line from a whole month down to a few days of the next read as a collapse (12-05
      // owner walk). It stands apart as a lighter hollow point marked "so far" (drawn below).
      const solidRuns: LinePt[][] = [];
      const partialPts: LinePt[] = [];
      for (const seg of segments) {
        let run: LinePt[] = [];
        for (let k = 0; k < seg.length; k++) {
          const p = seg[k];
          if (partial.has(p.i)) {
            partialPts.push(p);
            if (run.length > 0) { solidRuns.push(run); run = []; }
          } else run.push(p);
        }
        if (run.length > 0) solidRuns.push(run);
      }
      partialPts.forEach((p) => {
        const nearRight = p.x > padL + pw - 40;
        marks.push(
          <g key={`pp${si}-${p.i}`} className="chart-partial" data-partial-point="">
            <circle cx={p.x} cy={p.y} r={compact ? 3 : 4} fill={ink.ground} stroke={c} strokeOpacity={0.55} strokeWidth={1.6} />
            {si === 0 && (
              <text x={nearRight ? p.x - 7 : p.x + 7} y={Math.max(padT + 10, p.y - 7)} textAnchor={nearRight ? "end" : "start"} fontSize={11} fill={ink.muted}>so far</text>
            )}
          </g>,
        );
      });
      const drawableSegments = solidRuns.filter((seg) => seg.length >= 2);
      if (drawableSegments.length > 0) {
        const gradId = `${uid}-area-${si}`;
        defs.push(
          <linearGradient key={gradId} id={gradId} x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stopColor={c} stopOpacity={kind === "area" ? (stacked ? 0.45 : 0.28) : 0.2} />
            <stop offset="100%" stopColor={c} stopOpacity={stacked ? 0.08 : 0} />
          </linearGradient>,
        );
        drawableSegments.forEach((seg, segIdx) => {
          const d = `M${seg.map((p) => `${p.x},${p.y}`).join("L")}L${[...seg].reverse().map((p) => `${p.x},${p.y0}`).join("L")}Z`;
          marks.push(<path key={`a${si}-${segIdx}`} d={d} fill={`url(#${gradId})`} stroke="none" className="chart-area pointer-events-none" />);
          marks.push(
            <polyline
              key={`l${si}-${segIdx}`}
              className="chart-line"
              style={staggerStyle(si + segIdx * 0.5, 75, 280)}
              pathLength={1}
              fill="none"
              stroke={c}
              strokeWidth={compact ? 1.8 : 2.5}
              strokeLinecap="round"
              strokeLinejoin="round"
              points={seg.map((p) => `${p.x},${p.y}`).join(" ")}
            />,
          );
        });
      } else if (allPts.length >= 2 && partialPts.length === 0) {
        // Sparse series where every valid point is separated by nulls: connect with a subtle dashed guide
        marks.push(
          <polyline
            key={`ls${si}`}
            className="chart-area"
            fill="none"
            stroke={c}
            strokeWidth={compact ? 1.6 : 2}
            strokeDasharray="4 4"
            strokeLinecap="round"
            strokeLinejoin="round"
            points={allPts.map((p) => `${p.x},${p.y}`).join(" ")}
          />,
        );
      }
      const isolatedIndices = new Set(segments.filter((seg) => seg.length === 1).map((seg) => seg[0].i));
      if (allPts.length <= 40 || isolatedIndices.size > 0) {
        const dotPts = (allPts.length <= 40 ? allPts : allPts.filter((p) => isolatedIndices.has(p.i))).filter((p) => !partial.has(p.i));
        dotPts.forEach((p, idx) => {
          const isLastOrSolo = idx === dotPts.length - 1 || isolatedIndices.has(p.i);
          marks.push(
            <circle
              key={`p${si}-${p.i}`}
              className="chart-value transition-opacity duration-150"
              style={staggerStyle(idx, 16, 280)}
              cx={p.x}
              cy={p.y}
              r={compact ? (isLastOrSolo ? 2.5 : 2) : isLastOrSolo ? 4.5 : 3}
              fill={partial.has(p.i) ? ink.ground : outside(p.v) ? THRESHOLD[theme].late : c}
              data-outside={outside(p.v) ? "true" : undefined}
              fillOpacity={hoverIdx !== null ? 0.55 : 1}
              stroke={partial.has(p.i) ? c : !compact ? ink.ground : undefined}
              strokeWidth={partial.has(p.i) ? 1.8 : !compact ? 1.5 : undefined}
            />,
          );
        });
      }
      if (hoverIdx !== null) {
        const hv = s.values[hoverIdx];
        if (typeof hv === "number" && Number.isFinite(hv)) {
          let top = hv;
          if (stacked) {
            top = 0;
            for (let k = 0; k <= si; k++) {
              const kv = left[k]?.values[hoverIdx];
              if (typeof kv === "number" && Number.isFinite(kv)) top += kv;
            }
          }
          const hx = padL + band * (hoverIdx + 0.5);
          const hy = padT + ph - pos(top);
          marks.push(
            <circle
              key={`hr${si}`}
              data-hover=""
              cx={hx}
              cy={hy}
              r={compact ? 6.5 : 9.5}
              fill="none"
              stroke={c}
              strokeOpacity={0.34}
              strokeWidth={3}
              className="chart-hover-ring pointer-events-none"
            />,
            <circle
              key={`hp${si}`}
              data-hover=""
              cx={hx}
              cy={hy}
              r={compact ? 3.8 : 5.5}
              fill={c}
              stroke={ink.ground}
              strokeWidth={2}
              className="pointer-events-none"
            />,
          );
        }
      }
      // the latest point is marked larger, with its value, on a single-series line
      const last = [...allPts].reverse().find((p) => !partial.has(p.i));
      if (!compact && !stacked && left.length === 1 && last && last.y > padT + 14) {
        marks.push(<text key={`lv${si}`} className="chart-value" x={Math.min(last.x, padL + pw - 14)} y={last.y - 10} textAnchor="middle" fontSize={12} fontWeight={600} fill={ink.text}>{short(last.v)}</text>);
      }
    });
  } else {
    const pos0 = new Array(names.length).fill(0);
    const neg0 = new Array(names.length).fill(0);
    const useSemantic = Boolean(refLine?.semantic && !stacked && left.length === 1);
    // the largest bar is marked only where the chart's title says it is the largest
    const usePeakHighlight = peakExplained && !useSemantic && !stacked && left.length === 1 && kind !== "histogram";
    const peakColor = theme === "dark" ? "#5c9ce6" : "#0a62c9";
    const baseBarColor = theme === "dark" ? "#43566e" : "#b7c9df";
    let peakMag = -1;
    let hasDistinctVals = false;
    if (usePeakHighlight) {
      const nums = (left[0]?.values ?? [])
        .slice(0, names.length)
        .filter((v): v is number => typeof v === "number" && Number.isFinite(v));
      if (nums.length >= 2) {
        const mags = nums.map((v) => Math.abs(v));
        peakMag = Math.max(...mags);
        hasDistinctVals = Math.min(...mags) < peakMag;
      }
    }
    left.forEach((s, si) => {
      const seriesColor = colour(si, theme);
      s.values.slice(0, names.length).forEach((v, i) => {
        if (typeof v !== "number" || !Number.isFinite(v)) return;
        const c = useSemantic && refLine
          ? thresholdColour(v, refLine.value, theme)
          : usePeakHighlight
            ? !hasDistinctVals || Math.abs(v) === peakMag
              ? peakColor
              : baseBarColor
            : seriesColor;
        if (stacked) {
          const base = v >= 0 ? pos0 : neg0;
          marks.push(rect(i, base[i], base[i] + v, c, 0, 1, `b${si}-${i}`));
          base[i] += v;
        } else {
          marks.push(rect(i, 0, v, c, si, left.length, `b${si}-${i}`));
          // crisp bold value labels: rendered inside wide horizontal bars (high-contrast ink) or cleanly above vertical bars
          const room = across - pos(v);
          const barSpan = Math.abs(pos(v) - zero);
          if (!compact && left.length === 1 && n <= 16 && v >= 0) {
            const mid = band * i + band / 2;
            // the series' own decimals; a period still under way says so on its (lighter) bar
            const labelText = `${sameDecimals(v, s.values)}${!steps && partial.has(i) ? " so far" : ""}`;
            if (horizontal) {
              // values sit cleanly in the reserved right margin past the bar's end; fall back to inside only if truly tight
              const rightRoom = across - pos(v) + padR - 4;
              const outside = rightRoom >= labelText.length * 7 + 8;
              const inside = !outside && barSpan >= Math.max(46, labelText.length * 8 + 16) && band * 0.80 >= 15;
              if (outside) {
                marks.push(
                  <text key={`v${i}`} className="chart-value tabular-nums" x={padL + pos(v) + 6} y={padT + mid + 4} textAnchor="start" fontSize={11.5} fontWeight={600} fill={ink.text}>
                    {labelText}
                  </text>,
                );
              } else if (inside) {
                marks.push(
                  <text key={`v${i}`} className="chart-value tabular-nums" x={padL + pos(v) - 8} y={padT + mid + 4} textAnchor="end" fontSize={11.5} fontWeight={700} fill={inkForHex(c)}>
                    {labelText}
                  </text>,
                );
              }
            } else if (room + padT > 18) {
              marks.push(
                <text key={`v${i}`} className="chart-value tabular-nums" x={padL + mid} y={Math.max(12, padT + ph - pos(v) - 6)} textAnchor="middle" fontSize={11.5} fontWeight={600} fill={ink.text}>
                  {labelText}
                </text>,
              );
            }
          }
        }
      });
    });
  }
  right.forEach((s, k) => {
    const c = colour(left.length + k, theme);
    const rSegments: { x: number; y: number; i: number }[][] = [];
    let rCur: { x: number; y: number; i: number }[] = [];
    const rLimit = Math.min(s.values.length, names.length);
    for (let i = 0; i < rLimit; i++) {
      const v = s.values[i];
      if (typeof v !== "number" || !Number.isFinite(v)) {
        if (rCur.length > 0) {
          rSegments.push(rCur);
          rCur = [];
        }
        continue;
      }
      rCur.push({ i, x: padL + band * (i + 0.5), y: padT + ph - rpos(v) });
    }
    if (rCur.length > 0) rSegments.push(rCur);
    rSegments
      .filter((seg) => seg.length >= 2)
      .forEach((seg, segIdx) => {
        marks.push(
          <polyline
            key={`r${k}-${segIdx}`}
            className="chart-line"
            style={staggerStyle(k + 1 + segIdx * 0.5, 75, 280)}
            pathLength={1}
            fill="none"
            stroke={c}
            strokeWidth={2.5}
            strokeLinecap="round"
            strokeLinejoin="round"
            points={seg.map((p) => `${p.x},${p.y}`).join(" ")}
          />,
        );
      });
    rSegments.flat().forEach((p, idx) =>
      marks.push(
        <circle
          key={`rp${k}-${p.i}`}
          className="chart-value transition-opacity duration-150"
          style={staggerStyle(idx, 16, 280)}
          cx={p.x}
          cy={p.y}
          r={3.2}
          fill={ink.ground}
          stroke={c}
          strokeWidth={2}
        />,
      ),
    );
    if (hoverIdx !== null) {
      const hv = s.values[hoverIdx];
      if (typeof hv === "number" && Number.isFinite(hv)) {
        const hx = padL + band * (hoverIdx + 0.5);
        const hy = padT + ph - rpos(hv);
        marks.push(
          <circle key={`rhr${k}`} data-hover="" cx={hx} cy={hy} r={9} fill="none" stroke={c} strokeOpacity={0.34} strokeWidth={3} className="chart-hover-ring pointer-events-none" />,
          <circle key={`rhp${k}`} data-hover="" cx={hx} cy={hy} r={5} fill={c} stroke={ink.ground} strokeWidth={2} className="pointer-events-none" />,
        );
      }
    }
  });

  // the stated range as a quiet band (vertical charts): what lies outside it is marked
  let bandMark: ReactNode = null;
  if (refLine && !horizontal && (typeof refLine.low === "number" || typeof refLine.high === "number")) {
    const top = at(Math.min(hi, typeof refLine.high === "number" ? refLine.high : hi));
    const bottom = at(Math.max(lo, typeof refLine.low === "number" ? refLine.low : lo));
    bandMark = <rect data-reference-band="" x={padL} y={top} width={pw} height={Math.max(0, bottom - top)} fill={THRESHOLD[theme].ok} fillOpacity={0.08} />;
  }

  // Optional dashed reference / threshold line with clean badge (uses <path> to stay cleanly distinct from gridlines)
  let referenceMark: ReactNode = null;
  if (refLine && !compact && refLine.value >= lo && refLine.value <= hi) {
    const refColor = refLine.semantic ? THRESHOLD[theme].ok : ink.muted;
    const badgeText = refLine.label ?? short(refLine.value);
    const badgeW = Math.max(34, badgeText.length * 6.8 + 12);
    if (horizontal) {
      const rx = padL + pos(refLine.value);
      const bx = Math.min(Math.max(padL + 2, rx - badgeW / 2), padL + pw - badgeW);
      referenceMark = (
        <g data-reference-line="">
          <path d={`M ${rx} ${padT} L ${rx} ${padT + ph}`} fill="none" stroke={refColor} strokeWidth={1.5} strokeDasharray="5 4" strokeOpacity={0.9} />
          <rect x={bx} y={1} width={badgeW} height={16} rx={4} fill={ink.ground} stroke={refColor} strokeWidth={1} />
          <text x={bx + badgeW / 2} y={12} textAnchor="middle" fontSize={10} fontWeight={600} fill={refColor} className="tabular-nums">
            {badgeText}
          </text>
        </g>
      );
    } else {
      const ry = at(refLine.value);
      referenceMark = (
        <g data-reference-line="">
          <path d={`M ${padL} ${ry} L ${padL + pw} ${ry}`} fill="none" stroke={refColor} strokeWidth={1.5} strokeDasharray="5 4" strokeOpacity={0.9} />
          <rect x={padL + pw - badgeW - 4} y={Math.max(2, ry - 18)} width={badgeW} height={16} rx={4} fill={ink.ground} stroke={refColor} strokeWidth={1} />
          <text x={padL + pw - badgeW / 2 - 4} y={Math.max(13, ry - 7)} textAnchor="middle" fontSize={10} fontWeight={600} fill={refColor} className="tabular-nums">
            {badgeText}
          </text>
        </g>
      );
    }
  }

  const hover = (i: number) => (e: React.MouseEvent) => {
    const step = steps?.[i];
    const rows = steps
      ? step
        ? [
            { colour: undefined, name: step.total ? "Total" : "Change", value: full(step.total ? step.to : step.to - step.from, chart.currency) },
            ...(step.total ? [] : [{ colour: undefined, name: "Running total", value: full(step.to, chart.currency) }]),
          ]
        : []
      : series.map((s) => ({
          colour: refLine?.semantic && !stacked && left.length === 1 && s.values[i] !== null && s.values[i] !== undefined
            ? thresholdColour(s.values[i] as number, refLine.value, theme)
            : colour(s.axis === "right" ? left.length + right.indexOf(s) : left.indexOf(s), theme),
          name: human(s.name),
          value: formatTooltipValue(s.values[i], s.name, chart.currency),
        }));
    onTip.show(e, names[i] ?? "", rows);
  };

  const handleBandClick = (i: number) => {
    if (!onPointClick) return;
    const primary = left[0] ?? series[0];
    const step = steps?.[i];
    const val = steps ? (step ? (step.total ? step.to : step.to - step.from) : null) : primary?.values[i];
    onPointClick({
      label: names[i] ?? "",
      value: val ?? null,
      formatted: formatTooltipValue(val, primary?.name, chart.currency),
      series: primary ? human(primary.name) : undefined,
    });
  };

  const hoverGuide = hoverIdx !== null ? (
    horizontal ? (
      <rect
        data-hover=""
        x={padL}
        y={padT + band * hoverIdx}
        width={pw}
        height={band}
        rx={4}
        fill={ink.grid}
        fillOpacity={theme === "dark" ? 0.32 : 0.45}
        className="pointer-events-none"
      />
    ) : kind === "line" || kind === "area" || kind === "combo" ? (
      <path
        data-hover=""
        data-hover-crosshair=""
        d={`M 0 ${padT} L 0 ${padT + ph}`}
        fill="none"
        stroke={ink.axis}
        strokeWidth={1.25}
        strokeDasharray="3 3"
        className="chart-crosshair pointer-events-none"
        style={{ transform: `translateX(${padL + band * (hoverIdx + 0.5)}px)` }}
      />
    ) : (
      <rect
        data-hover=""
        x={padL + band * hoverIdx}
        y={padT}
        width={band}
        height={ph}
        rx={4}
        fill={ink.grid}
        fillOpacity={theme === "dark" ? 0.25 : 0.35}
        className="pointer-events-none"
      />
    )
  ) : null;

  return (
    <Svg chart={chart} width={width} height={height}>
      {defs.length > 0 && <defs>{defs}</defs>}
      {axis.map((t) => (horizontal ? (
        <g key={t}>
          <text x={padL + pos(t)} y={height - 6} textAnchor="middle" fontSize={11} fill={ink.muted} className="tabular-nums">{short(t)}</text>
        </g>
      ) : (
        <g key={t}>
          <line x1={padL} x2={padL + pw} y1={at(t)} y2={at(t)} stroke={ink.grid} strokeWidth={1} opacity={0.7} strokeDasharray="3 3" />
          <text x={padL - 6} y={at(t) + 4} textAnchor="end" fontSize={11} fill={ink.muted} className="tabular-nums">{short(t)}</text>
        </g>
      )))}
      {rAxis?.map((t) => (
        <text key={`r${t}`} x={width - padR + 6} y={padT + ph - rpos(t) + 4} fontSize={11} fill={ink.muted} className="tabular-nums">{short(t)}</text>
      ))}
      {hoverGuide}
      {horizontal ? (
        <line x1={padL + zero} x2={padL + zero} y1={padT} y2={padT + ph} stroke={ink.axis} strokeWidth={1} />
      ) : (
        <line x1={padL} x2={padL + pw} y1={padT + ph - zero} y2={padT + ph - zero} stroke={ink.axis} strokeWidth={1} />
      )}
      {marks}
      {bandMark}
      {referenceMark}
      {names.map((l, i) => {
        if (i % every) return null;
        if (horizontal) {
          return (
            <text key={`x${i}`} x={6} y={padT + band * (i + 0.5) + 4} textAnchor="start" fontSize={12.5} fontWeight={hoverIdx === i ? 600 : 400} fill={ink.text}>
              <title>{l}</title>
              {clip(l, hLabelChars)}
            </text>
          );
        }
        // Compact month ticks ("May 2026" -> "May '26") on tighter bands so adjacent months never touch
        const mTick = !rotate && (band < 72 || monthAxis) ? /^([A-Z][a-z]{2})\s+20(\d{2})$/.exec(l) : null;
        const maxFlatChars = Math.max(compact ? 10 : 16, Math.floor((band * every - 8) / 6.8));
        const shownTick = mTick ? `${mTick[1]} '${mTick[2]}` : clip(l, rotate ? tilt : maxFlatChars);
        return (
          <text
            key={`x${i}`}
            x={padL + band * (i + 0.5)}
            y={padT + ph + 15}
            fontSize={11}
            fill={hoverIdx === i ? ink.text : ink.muted}
            fontWeight={hoverIdx === i ? 600 : 400}
            textAnchor={rotate ? "end" : "middle"}
            transform={rotate ? `rotate(-45 ${padL + band * (i + 0.5)} ${padT + ph + 15})` : undefined}
          >
            {shownTick}
            {shownTick !== l && <title>{l}</title>}
          </text>
        );
      })}
      {names.map((l, i) => (
        <rect
          key={`h${i}`}
          data-hover=""
          x={horizontal ? padL : padL + band * i}
          y={horizontal ? padT + band * i : padT}
          width={horizontal ? pw : band}
          height={horizontal ? band : ph}
          fill="transparent"
          className={onPointClick ? "cursor-pointer" : undefined}
          onMouseMove={(e) => { setHoverIdx(i); hover(i)(e); }}
          onMouseLeave={() => { setHoverIdx(null); onTip.hide(); }}
          onClick={() => handleBandClick(i)}
        />
      ))}
    </Svg>
  );
}

// ---------------------------------------------------------------------- other kinds

function Funnel({ chart, theme, onTip, fit = 0, onPointClick }: { chart: AskChart; theme: Theme; onTip: ReturnType<typeof useTip>; fit?: number; onPointClick?: (point: ChartPointSelection) => void }) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const ink = INK[theme];
  const values = chart.series[0]?.values ?? [];
  const safeVals = values.map((v) => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0));
  const max = Math.max(1e-9, ...safeVals);
  const conv = conversion(values);
  const width = fit > 0 ? Math.max(320, fit) : W;
  const labelW = Math.min(200, Math.max(96, Math.round(width * 0.28)));
  const rightW = Math.min(116, Math.max(82, Math.round(width * 0.18)));
  const barAreaW = Math.max(80, width - labelW - rightW - 24);
  const labelChars = Math.max(12, Math.floor((labelW - 8) / 6.8));
  const row = 34;
  const height = Math.max(row * values.length + 8, 60);
  return (
    <Svg chart={chart} width={width} height={height}>
      {values.map((v, i) => {
        const w = (safeVals[i] / max) * barAreaW;
        const y = 4 + i * row;
        const baseOpacity = 1 - i * (0.45 / Math.max(1, values.length));
        const fillOpacity = hoverIdx !== null && hoverIdx !== i ? baseOpacity * 0.45 : baseOpacity;
        const seriesName = chart.series[0]?.name ?? "value";
        return (
          <g
            key={i}
            className={onPointClick ? "cursor-pointer" : undefined}
            onMouseMove={(e) => {
              setHoverIdx(i);
              onTip.show(e, chart.labels[i], [
                { colour: colour(0, theme), name: human(seriesName), value: formatTooltipValue(v, seriesName, chart.currency) },
                ...(conv[i].ofPrev !== null ? [{ name: "Of the step before", value: `${Math.round((conv[i].ofPrev ?? 0) * 100)}%` }] : []),
                ...(conv[i].ofFirst !== null && i > 0 ? [{ name: "Of the first step", value: `${Math.round((conv[i].ofFirst ?? 0) * 100)}%` }] : []),
              ]);
            }}
            onMouseLeave={() => { setHoverIdx(null); onTip.hide(); }}
            onClick={() => onPointClick?.({ label: chart.labels[i], value: v ?? null, formatted: formatTooltipValue(v, seriesName, chart.currency), series: human(seriesName) })}
          >
            <text x={labelW} y={y + row / 2 + 4} textAnchor="end" fontSize={12} fontWeight={hoverIdx === i ? 600 : 400} fill={ink.text}>
              <title>{chart.labels[i]}</title>
              {clip(chart.labels[i], labelChars)}
            </text>
            <rect
              x={labelW + 10 + (barAreaW - w) / 2}
              y={y + 3}
              width={Math.max(w, 2)}
              height={row - 8}
              rx={4}
              ry={4}
              className="chart-funnel-bar transition-opacity duration-150"
              data-active={hoverIdx === i ? "true" : undefined}
              style={staggerStyle(i, 24, 320)}
              fill={colour(0, theme)}
              fillOpacity={fillOpacity}
            />
            <text x={labelW + 18 + barAreaW} y={y + row / 2 + 4} fontSize={12} fontWeight={hoverIdx === i ? 600 : 400} fill={ink.text} className="tabular-nums">
              {short(v ?? 0)}
              {i > 0 && conv[i].ofPrev !== null ? <tspan fill={ink.muted}>{`  ${Math.round((conv[i].ofPrev ?? 0) * 100)}%`}</tspan> : null}
            </text>
          </g>
        );
      })}
    </Svg>
  );
}

// 12-color distinguishable editorial palette for pie/donut slices (no purple, no neon cyan),
// so 12-month pies never repeat identical shades.
export const PIE_PALETTE: Record<Theme, string[]> = {
  light: [
    "#2b6cb0", // deep steel blue
    "#2f855a", // forest sage
    "#c05621", // burnt sienna
    "#b7791f", // warm ochre
    "#c53030", // crimson
    "#2c7a7b", // deep teal
    "#689f38", // olive green
    "#9c4221", // rust terracotta
    "#3182ce", // cerulean blue
    "#975a16", // bronze amber
    "#285e61", // pine teal
    "#4a5568", // slate graphite
  ],
  dark: [
    "#5c9ce6",
    "#5da56f",
    "#d98245",
    "#dca138",
    "#d95b48",
    "#4ca6a8",
    "#8fb35a",
    "#c9724e",
    "#7ea6d6",
    "#c9973e",
    "#5db5a8",
    "#94a3b8",
  ],
};

function pieColour(i: number, theme: Theme): string {
  const p = PIE_PALETTE[theme];
  return p[((i % p.length) + p.length) % p.length];
}

function Pie({ chart, theme, onTip, fit = 0, onPointClick }: { chart: AskChart; theme: Theme; onTip: ReturnType<typeof useTip>; fit?: number; onPointClick?: (point: ChartPointSelection) => void }) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);
  const ink = INK[theme];
  const values = (chart.series[0]?.values ?? []).map((v) => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v : 0));
  const rawTotal = values.reduce((a, b) => a + b, 0);
  const total = rawTotal > 0 ? rawTotal : 1;
  const hasFractionalPct = values.some((v) => Math.round((v / total) * 1000) % 10 !== 0);
  const fmtPct = (v: number) => {
    const pct = Math.round((v / total) * 1000) / 10;
    return hasFractionalPct ? `${pct.toFixed(1)}%` : `${pct.toFixed(0)}%`;
  };
  const stackedLayout = fit > 0 && fit < 460;
  const width = stackedLayout ? Math.max(300, fit) : W;
  const legendRowH = stackedLayout ? 24 : 26;
  const r = stackedLayout ? 90 : 112;
  const cx = stackedLayout ? Math.round(width / 2) : 130;
  const height = stackedLayout
    ? Math.max(240, 214 + chart.labels.length * legendRowH + 12)
    : Math.max(262, 24 + chart.labels.length * legendRowH + 10);
  const cy = stackedLayout ? 106 : Math.max(130, Math.round(height / 2));
  const hole = chart.kind === "donut" ? r * 0.58 : 0;
  let angle = -Math.PI / 2;
  const arc = (a0: number, a1: number) => {
    const large = a1 - a0 > Math.PI ? 1 : 0;
    const p = (a: number, rr: number) => `${cx + rr * Math.cos(a)},${cy + rr * Math.sin(a)}`;
    if (a1 - a0 >= Math.PI * 2 - 1e-6) a1 = a0 + Math.PI * 2 - 1e-4;
    return hole
      ? `M${p(a0, r)} A${r},${r} 0 ${large} 1 ${p(a1, r)} L${p(a1, hole)} A${hole},${hole} 0 ${large} 0 ${p(a0, hole)} Z`
      : `M${cx},${cy} L${p(a0, r)} A${r},${r} 0 ${large} 1 ${p(a1, r)} Z`;
  };
  const showSliceTip = (e: React.MouseEvent, i: number) => {
    setHoverIdx(i);
    const v = values[i] ?? 0;
    onTip.show(e, chart.labels[i], [
      {
        colour: pieColour(i, theme),
        name: fmtPct(v),
        value: full(chart.series[0]?.values[i], chart.currency),
      },
    ]);
  };
  const clickSlice = (i: number) => {
    onPointClick?.({
      label: chart.labels[i],
      value: chart.series[0]?.values[i] ?? null,
      formatted: full(chart.series[0]?.values[i], chart.currency),
      series: chart.series[0] ? human(chart.series[0].name) : undefined,
    });
  };
  const activeV = hoverIdx !== null ? values[hoverIdx] : null;
  const legendX = stackedLayout ? 12 : 284;
  const legendRightX = stackedLayout ? width - 12 : W - 14;
  const legendTopY = stackedLayout ? 218 : Math.max(18, Math.round((height - chart.labels.length * legendRowH) / 2));
  const legendLabelChars = Math.max(
    14,
    Math.floor((legendRightX - legendX - 18 - 104) / 6.8),
  );
  return (
    <Svg chart={chart} width={width} height={height}>
      {values.map((v, i) => {
        const a0 = angle;
        angle += (v / total) * Math.PI * 2;
        const active = hoverIdx === i;
        const opacity = hoverIdx !== null && !active ? 0.42 : 1;
        return v > 0 ? (
          <path
            key={i}
            d={arc(a0, angle)}
            fill={pieColour(i, theme)}
            fillOpacity={opacity}
            stroke={ink.ground}
            strokeWidth={1.5}
            data-active={active ? "true" : undefined}
            style={{
              "--slice-ox": `${cx}px`,
              "--slice-oy": `${cy}px`,
              "--chart-delay": `${Math.min(i * 22, 260)}ms`,
            } as CSSProperties}
            className={cn("chart-slice transition-opacity duration-150", onPointClick && "cursor-pointer")}
            onMouseMove={(e) => showSliceTip(e, i)}
            onMouseLeave={() => { setHoverIdx(null); onTip.hide(); }}
            onClick={() => clickSlice(i)}
          />
        ) : null;
      })}
      {hole > 0 && (
        <>
          <text x={cx} y={cy + 2} textAnchor="middle" fontSize={stackedLayout ? 18 : 20} fontWeight={600} fill={ink.text} className="chart-value tabular-nums">
            {activeV !== null ? short(activeV) : short(rawTotal)}
          </text>
          <text x={cx} y={cy + 20} textAnchor="middle" fontSize={11} fill={ink.muted} className="chart-value tabular-nums">
            {hoverIdx !== null
              ? `${fmtPct(activeV ?? 0)} · ${clip(chart.labels[hoverIdx] ?? "", 12)}`
              : chart.currency
                ? `total ${chart.currency}`
                : "total"}
          </text>
        </>
      )}
      {chart.labels.map((l, i) => {
        const rowY = legendTopY + i * legendRowH;
        const dimmed = hoverIdx !== null && hoverIdx !== i;
        return (
          <g
            key={`k${i}`}
            opacity={dimmed ? 0.5 : 1}
            className={cn("transition-opacity duration-150", onPointClick && "cursor-pointer")}
            onMouseMove={(e) => showSliceTip(e, i)}
            onMouseLeave={() => { setHoverIdx(null); onTip.hide(); }}
            onClick={() => clickSlice(i)}
          >
            <rect x={legendX} y={rowY} width={10} height={10} rx={2.5} fill={pieColour(i, theme)} />
            <text x={legendX + 18} y={rowY + 9} fontSize={12} fontWeight={hoverIdx === i ? 600 : 400} fill={ink.text}>
              <title>{l}</title>
              {clip(l, legendLabelChars)}
            </text>
            <text x={legendRightX} y={rowY + 9} fontSize={12} fontWeight={hoverIdx === i ? 600 : 400} fill={hoverIdx === i ? ink.text : ink.muted} textAnchor="end" className="tabular-nums">
              {`${fmtPct(values[i] ?? 0)}  ${short(values[i] ?? 0)}`}
            </text>
          </g>
        );
      })}
    </Svg>
  );
}

function Scatter({ chart, theme, onTip, fit = 0, onPointClick }: { chart: AskChart; theme: Theme; onTip: ReturnType<typeof useTip>; fit?: number; onPointClick?: (point: ChartPointSelection) => void }) {
  const [hoverKey, setHoverKey] = useState<string | null>(null);
  const ink = INK[theme];
  const width = fit > 0 ? Math.max(300, fit) : W;
  const xs = chart.xs ?? [];
  const known = xs.filter((v): v is number => typeof v === "number" && Number.isFinite(v));
  const xa = known.length > 0 ? ticks(Math.min(...known), Math.max(...known)) : [0, 1];
  const [ylo, yhi] = extent(chart.series);
  const yVals = chart.series.flatMap((s) => s.values.filter((v): v is number => typeof v === "number" && Number.isFinite(v)));
  const ya = yVals.length > 0 ? ticks(Math.min(ylo, ...yVals), Math.max(yhi, ...yVals)) : [0, 1];
  const [padL, padB, padR, padT] = [52, 42, 16, 18];
  const pw = Math.max(40, width - padL - padR);
  const ph = H - padB - padT;
  const X = (v: number) => padL + ((v - xa[0]) / (xa[xa.length - 1] - xa[0] || 1)) * pw;
  const Y = (v: number) => padT + ph - ((v - ya[0]) / (ya[ya.length - 1] - ya[0] || 1)) * ph;
  const trend = chart.trend;

  // Quadrant mean crosshairs (Avg X, Avg Y) across paired valid points
  const pairs: { x: number; y: number }[] = [];
  for (const s of chart.series) {
    s.values.forEach((v, i) => {
      const xv = xs[i];
      if (typeof v === "number" && Number.isFinite(v) && typeof xv === "number" && Number.isFinite(xv)) {
        pairs.push({ x: xv, y: v });
      }
    });
  }
  const avgX = pairs.length >= 2 ? pairs.reduce((sum, p) => sum + p.x, 0) / pairs.length : null;
  const avgY = pairs.length >= 2 ? pairs.reduce((sum, p) => sum + p.y, 0) / pairs.length : null;
  const avgXLabel = avgX !== null ? `Avg X: ${short(avgX)}` : "";
  const avgYLabel = avgY !== null ? `Avg Y: ${short(avgY)}` : "";

  return (
    <Svg chart={chart} width={width}>
      {ya.map((t) => (
        <g key={`y${t}`}>
          <line x1={padL} x2={padL + pw} y1={Y(t)} y2={Y(t)} stroke={ink.grid} strokeWidth={1} strokeOpacity={theme === "dark" ? 0.85 : 0.75} />
          <text x={padL - 6} y={Y(t) + 4} textAnchor="end" fontSize={11} fill={ink.muted} className="tabular-nums">{short(t)}</text>
        </g>
      ))}
      {xa.map((t) => (
        <text key={`x${t}`} x={X(t)} y={padT + ph + 16} textAnchor="middle" fontSize={11} fill={ink.muted} className="tabular-nums">{short(t)}</text>
      ))}
      <text x={padL + pw} y={H - 4} textAnchor="end" fontSize={11} fill={ink.muted}>{human(chart.x)}</text>
      {avgX !== null && avgY !== null && (
        <g data-quadrant-crosshair="">
          <path
            d={`M ${X(avgX)} ${padT} L ${X(avgX)} ${padT + ph}`}
            fill="none"
            stroke={ink.muted}
            strokeOpacity={0.6}
            strokeWidth={1.25}
            strokeDasharray="4 4"
          />
          <path
            d={`M ${padL} ${Y(avgY)} L ${padL + pw} ${Y(avgY)}`}
            fill="none"
            stroke={ink.muted}
            strokeOpacity={0.6}
            strokeWidth={1.25}
            strokeDasharray="4 4"
          />
          <rect
            x={Math.min(Math.max(padL + 2, X(avgX) - (avgXLabel.length * 3.4 + 6)), padL + pw - (avgXLabel.length * 6.8 + 12))}
            y={1}
            width={avgXLabel.length * 6.8 + 12}
            height={15}
            rx={3}
            fill={ink.ground}
            stroke={ink.axis}
            strokeWidth={1}
          />
          <text
            x={Math.min(Math.max(padL + 2 + (avgXLabel.length * 3.4 + 6), X(avgX)), padL + pw - (avgXLabel.length * 3.4 + 6))}
            y={11.5}
            textAnchor="middle"
            fontSize={10}
            fontWeight={600}
            fill={ink.muted}
            className="tabular-nums"
          >
            {avgXLabel}
          </text>
          <rect
            x={padL + pw - (avgYLabel.length * 6.8 + 12) - 4}
            y={Math.max(padT + 2, Y(avgY) - 18)}
            width={avgYLabel.length * 6.8 + 12}
            height={15}
            rx={3}
            fill={ink.ground}
            stroke={ink.axis}
            strokeWidth={1}
          />
          <text
            x={padL + pw - (avgYLabel.length * 3.4 + 6) - 4}
            y={Math.max(padT + 12.5, Y(avgY) - 7.5)}
            textAnchor="middle"
            fontSize={10}
            fontWeight={600}
            fill={ink.muted}
            className="tabular-nums"
          >
            {avgYLabel}
          </text>
        </g>
      )}
      {chart.series.map((s, si) => s.values.map((v, i) => {
        const xv = xs[i];
        if (typeof v !== "number" || !Number.isFinite(v) || typeof xv !== "number" || !Number.isFinite(xv)) return null;
        const key = `${si}-${i}`;
        const active = hoverKey === key;
        const dimmed = hoverKey !== null && !active;
        const cx = X(xv);
        const cy = Y(v);
        const c = colour(si, theme);
        return (
          <g key={key}>
            {active && (
              <circle
                data-hover=""
                cx={cx}
                cy={cy}
                r={12.5}
                fill="none"
                stroke={c}
                strokeOpacity={0.38}
                strokeWidth={3}
                className="chart-hover-ring pointer-events-none"
              />
            )}
            <circle
              cx={cx}
              cy={cy}
              r={active ? 8.5 : 6.5}
              fill={c}
              fillOpacity={dimmed ? 0.3 : active ? 0.95 : 0.68}
              stroke={active ? ink.ground : c}
              strokeOpacity={0.95}
              strokeWidth={active ? 2 : 1.25}
              data-active={active ? "true" : undefined}
              style={staggerStyle(i, 18, 340)}
              className={cn("chart-dot transition-opacity duration-150", onPointClick && "cursor-pointer")}
              onMouseMove={(e) => {
                setHoverKey(key);
                onTip.show(e, chart.labels[i], [
                  { name: human(chart.x), value: full(xv) },
                  { colour: c, name: human(s.name), value: formatTooltipValue(v, s.name, chart.currency) },
                ]);
              }}
              onMouseLeave={() => { setHoverKey(null); onTip.hide(); }}
              onClick={() => onPointClick?.({ label: chart.labels[i], value: v, formatted: formatTooltipValue(v, s.name, chart.currency), series: human(s.name) })}
            />
          </g>
        );
      }))}
      {trend && Number.isFinite(trend.slope) && Number.isFinite(trend.intercept) && (
        <line className="chart-area" x1={X(xa[0])} x2={X(xa[xa.length - 1])} y1={Y(trend.slope * xa[0] + trend.intercept)} y2={Y(trend.slope * xa[xa.length - 1] + trend.intercept)}
          stroke={ink.text} strokeOpacity={0.65} strokeWidth={1.75} strokeDasharray="5 4" />
      )}
    </Svg>
  );
}

function Heatmap({ chart, theme, onTip, onPointClick }: { chart: AskChart; theme: Theme; onTip: ReturnType<typeof useTip>; onPointClick?: (point: ChartPointSelection) => void }) {
  const uid = useId().replace(/:/g, "");
  const [hoverCell, setHoverCell] = useState<{ r: number; c: number } | null>(null);
  const heatKeyId = `${uid}-heat-key`;
  const ink = INK[theme];
  const cells = chart.series.flatMap((s) => s.values.filter((v): v is number => typeof v === "number" && Number.isFinite(v)));
  const [lo, hi] = cells.length > 0 ? [Math.min(...cells), Math.max(...cells)] : [0, 1];
  const mid = (lo + hi) / 2;
  const cols = chart.labels.length;
  const rows = chart.series.length;
  const maxRowName = chart.series.length > 0 ? Math.max(...chart.series.map((s) => Math.min(24, s.name.length))) : 6;
  const maxColName = chart.labels.length > 0 ? Math.max(...chart.labels.map((l) => Math.min(16, String(l).length))) : 6;
  const colSlantDown = Math.ceil(maxColName * 6.5 * Math.sin((40 * Math.PI) / 180)) + 26;
  const padL = Math.max(52, Math.min(180, 14 + maxRowName * 6.8));
  const scaleRailW = 64;
  const cw = Math.max(10, Math.min(56, (W - padL - scaleRailW - 12) / Math.max(cols, 1)));
  const ch = Math.max(16, Math.min(30, 340 / Math.max(rows, 1)));
  const gridH = ch * rows;
  const height = Math.max(132, 10 + gridH + colSlantDown);
  const width = Math.max(W, padL + cw * cols + scaleRailW + 12);
  const every = Math.max(1, Math.ceil(22 / Math.max(1, cw)));
  const barX = padL + cw * cols + 16;
  const barH = Math.max(64, Math.min(gridH, 160));
  const barY = 10 + Math.max(0, (gridH - barH) / 2);
  const valueSeriesName = chart.spec?.y?.[0] ?? "value";
  return (
    <Svg chart={chart} width={width} height={height}>
      {chart.series.map((s, r) => (
        <g key={r}>
          <text x={padL - 8} y={10 + ch * r + ch / 2 + 4} textAnchor="end" fontSize={11.5} fontWeight={hoverCell?.r === r ? 600 : 400} fill={ink.text}>
            <title>{s.name}</title>
            {clip(s.name, 24)}
          </text>
          {s.values.map((v, c) => {
            const active = hoverCell?.r === r && hoverCell?.c === c;
            const dimmed = hoverCell !== null && !active;
            const known = typeof v === "number" && Number.isFinite(v);
            return (
              <rect
                key={c}
                x={padL + cw * c}
                y={10 + ch * r}
                width={Math.max(2, cw - 2)}
                height={Math.max(2, ch - 2)}
                rx={3}
                fill={!known ? ink.grid : ramp(v, lo, hi, theme)}
                fillOpacity={dimmed ? 0.6 : 1}
                stroke={active ? ink.text : undefined}
                strokeWidth={active ? 1.5 : undefined}
                data-active={active ? "true" : undefined}
                style={staggerStyle(r * cols + c, 14, 340)}
                className={cn("chart-cell transition-opacity duration-150", onPointClick && "cursor-pointer")}
                onMouseMove={(e) => {
                  setHoverCell({ r, c });
                  onTip.show(e, `${s.name} · ${chart.labels[c]}`, [{ name: human(valueSeriesName), value: formatTooltipValue(v, valueSeriesName, chart.currency) }]);
                }}
                onMouseLeave={() => { setHoverCell(null); onTip.hide(); }}
                onClick={() => onPointClick?.({ label: `${s.name} · ${chart.labels[c]}`, value: known ? v : null, formatted: formatTooltipValue(v, valueSeriesName, chart.currency), series: human(valueSeriesName) })}
              />
            );
          })}
          {cw >= 26 && ch >= 15 && s.values.map((v, c) => (typeof v !== "number" || !Number.isFinite(v) ? null : (
            <text
              key={`n${c}`}
              x={padL + cw * c + (cw - 2) / 2}
              y={10 + ch * r + (ch - 2) / 2 + 3.5}
              textAnchor="middle"
              fontSize={10.5}
              fontWeight={600}
              pointerEvents="none"
              className="tabular-nums"
              fill={inkOn(v, lo, hi, theme)}
            >
              {short(v)}
            </text>
          )))}
        </g>
      ))}
      {chart.labels.map((l, c) => (c % every ? null : (
        <text key={c} x={padL + cw * (c + 0.5)} y={10 + gridH + 14} fontSize={10.5} fontWeight={hoverCell?.c === c ? 600 : 400} fill={hoverCell?.c === c ? ink.text : ink.muted} textAnchor="end"
          transform={`rotate(-40 ${padL + cw * (c + 0.5)} ${10 + gridH + 14})`}>{clip(l, 16)}</text>
      )))}
      <defs>
        <linearGradient id={heatKeyId} x1="0" y1="1" x2="0" y2="0">
          <stop offset="0%" stopColor={ramp(lo, lo, hi, theme)} />
          <stop offset="50%" stopColor={ramp(mid, lo, hi, theme)} />
          <stop offset="100%" stopColor={ramp(hi, lo, hi, theme)} />
        </linearGradient>
      </defs>
      <g data-heatmap-scale="">
        <rect x={barX} y={barY} width={10} height={barH} rx={3} fill={`url(#${heatKeyId})`} stroke={ink.axis} strokeWidth={0.75} />
        <text x={barX + 16} y={barY + 8} fontSize={10} fontWeight={500} fill={ink.muted} className="tabular-nums">{short(hi)}</text>
        <text x={barX + 16} y={barY + barH / 2 + 3.5} fontSize={10} fill={ink.muted} className="tabular-nums">{short(mid)}</text>
        <text x={barX + 16} y={barY + barH} fontSize={10} fontWeight={500} fill={ink.muted} className="tabular-nums">{short(lo)}</text>
      </g>
    </Svg>
  );
}

function ColourTable({ chart, theme }: { chart: AskChart; theme: Theme }) {
  const ranges = chart.series.map((s) => {
    const v = s.values.filter((x): x is number => typeof x === "number" && Number.isFinite(x));
    return (v.length > 0 ? [Math.min(...v), Math.max(...v)] : [0, 1]) as [number, number];
  });
  return (
    <div className="chart-table-enter max-h-[420px] overflow-auto">
      <table className="w-full border-collapse text-[12px] tabular-nums">
        <thead className="sticky top-0 bg-bg">
          <tr className="border-b border-border text-left text-muted">
            <th className="px-2 py-1.5 font-medium">{human(chart.x)}</th>
            {chart.series.map((s) => <th key={s.name} className="px-2 py-1.5 text-right font-medium">{human(s.name)}</th>)}
          </tr>
        </thead>
        <tbody>
          {chart.labels.map((l, i) => (
            <tr key={i} className="border-t border-border/70 first:border-t-0 transition-colors hover:bg-hover/35">
              <td className="px-2 py-1.5">{l}</td>
              {chart.series.map((s, si) => {
                const v = s.values[i];
                const [lo, hi] = ranges[si];
                const known = typeof v === "number" && Number.isFinite(v);
                return (
                  <td key={si} className="px-2 py-1.5 text-right whitespace-nowrap" title={full(v, chart.currency)}
                    style={known ? { background: ramp(v, lo, hi, theme), color: inkOn(v, lo, hi, theme) } : undefined}>
                    {known ? full(v) : ""}
                  </td>
                );
              })}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Kpis({ chart, theme }: { chart: AskChart; theme: Theme }) {
  return (
    <div className="grid grid-cols-[repeat(auto-fill,minmax(170px,1fr))] gap-x-6 gap-y-4">
      {chart.series.map((s, si) => {
        // the latest value and the one before it, by their place on the axis (a null skipped)
        const at = s.values.flatMap((v, i) => (typeof v === "number" && Number.isFinite(v) ? [i] : []));
        const vals = at.map((i) => s.values[i] as number);
        const now = vals[vals.length - 1];
        const before = vals.length > 1 ? vals[vals.length - 2] : null;
        const change = before !== null && now !== undefined ? now - before : null;
        const nowLabel = at.length ? chart.labels[at[at.length - 1]] : undefined;
        const beforeLabel = at.length > 1 ? chart.labels[at[at.length - 2]] : undefined;
        const [lo, hi] = vals.length > 0 ? [Math.min(...vals), Math.max(...vals)] : [0, 1];
        return (
          <div key={s.name} className="chart-kpi-enter pt-0" style={staggerStyle(si, 45, 240)} data-testid="kpi-tile">
            <svg className="mb-2 block h-0.5 w-full" viewBox="0 0 100 2" preserveAspectRatio="none" aria-hidden>
              <rect width={100} height={2} fill={colour(si, theme)} />
            </svg>
            <div className="text-[12px] text-muted">{human(s.name)}</div>
            <div className="text-[26px] font-semibold leading-8 tabular-nums" title={full(now, chart.currency)}>
              {now === undefined ? "–" : full(now)}
              {chart.currency && <span className="ml-1 text-[13px] font-normal text-muted">{chart.currency}</span>}
            </div>
            {change !== null && (
              <div className={cn("text-[12px] tabular-nums", change > 0 ? "text-ok" : change < 0 ? "text-late" : "text-muted")}>
                {`${change >= 0 ? "▲" : "▼"} ${full(Math.abs(change))}`}
                {before ? ` (${change >= 0 ? "+" : "−"}${Math.abs(Math.round((change / before) * 1000) / 10)}%)` : ""}
                <span className="text-muted">
                  {nowLabel !== undefined && beforeLabel !== undefined
                    ? `, ${dateLabel(nowLabel)}${nowLabel === chart.open_period ? " so far" : ""} vs ${dateLabel(beforeLabel)}${beforeLabel === chart.first_period ? " (part)" : ""}`
                    : " vs the row before"}
                </span>
              </div>
            )}
            {vals.length > 2 && (
              <svg viewBox="0 0 120 28" className="mt-1 h-7 w-[120px]" aria-hidden>
                <polyline className="chart-spark-line" pathLength={1} fill="none" stroke={colour(si, theme)} strokeWidth={1.5} strokeLinecap="round" strokeLinejoin="round"
                  points={vals.map((v, i) => `${(i / (vals.length - 1)) * 118 + 1},${27 - ((v - lo) / (hi - lo || 1)) * 25}`).join(" ")} />
              </svg>
            )}
          </div>
        );
      })}
    </div>
  );
}

// ---------------------------------------------------------------------- the frame

/** The series legend: a square in each series' colour and its name. */
/** What names a chart's colours: its series and their colours, or (one series, no legend)
 * a line saying what the axes are. Shared by the screen and the PNG. */
export function chartKey(chart: AskChart, theme: Theme): { items: { name: string; colour: string }[]; caption: string } {
  const names = chart.panels?.[0]?.series ?? chart.series;
  const none = { items: [], caption: "" };
  if (["pie", "donut", "heatmap", "table", "kpi", "funnel"].includes(chart.kind)) return none;
  // a ranking's measures each head their own small chart: no caption repeats the first
  if (chart.spec?.facet === RANK_MEASURES) return none;
  if (names.length < 2 || chart.kind === "waterfall") {
    const one = names[0];
    if (!one) return none;
    const by = (chart.x ?? "").replace(/_/g, " ").trim();
    const caption = chart.kind === "scatter" ? `Each dot is one row: ${by} along the bottom, ${human(one.name).toLowerCase()} up the side. Point at a dot for its name.`
      : chart.kind === "histogram" ? `Rows by ${human(one.name).toLowerCase()}`
      // one generic series ("value", "count") is named by the chart's title: no caption repeats it
      : /^(value|count|n|total|amount)$/i.test(one.name.trim()) ? "" : human(one.name);
    return { items: [], caption };
  }
  const left = names.filter((s) => s.axis !== "right");
  const right = names.filter((s) => s.axis === "right");
  return {
    items: names.map((s) => ({
      name: `${human(s.name)}${s.axis === "right" ? " (scale on the right)" : ""}`,
      colour: colour(s.axis === "right" ? left.length + right.indexOf(s) : left.indexOf(s), theme),
    })),
    caption: "",
  };
}

function Legend({ chart, theme }: { chart: AskChart; theme: Theme }) {
  const { items, caption } = chartKey(chart, theme);
  if (caption) return <div className="text-[12px] text-muted" data-testid="axis-caption">{caption}</div>;
  if (!items.length) return null;
  if (items.length > 12) {
    return (
      <details className="text-[12px] text-muted" data-testid="chart-legend-collapsed">
        <summary className="cursor-pointer select-none hover:text-fg">
          Legend ({items.length} series)
        </summary>
        <div className="mt-1.5 flex max-h-28 flex-wrap gap-x-3 gap-y-1 overflow-y-auto">
          {items.map((s) => (
            <span key={s.name} className="inline-flex items-center gap-1.5">
              <svg width={10} height={10} className="shrink-0" aria-hidden>
                <rect width={10} height={10} rx={2} fill={s.colour} />
              </svg>
              {s.name}
            </span>
          ))}
        </div>
      </details>
    );
  }
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 text-[12px] text-muted">
      {items.map((s) => (
        <span key={s.name} className="inline-flex items-center gap-1.5">
          <svg width={10} height={10} className="shrink-0" aria-hidden>
            <rect width={10} height={10} rx={2} fill={s.colour} />
          </svg>
          {s.name}
        </span>
      ))}
    </div>
  );
}

/** What the chart is drawn from and what it leaves out, in a line. */
export function chartNotes(chart: AskChart, opts?: { includeAggregation?: boolean }): string[] {
  const out: string[] = [];
  if (chart.aggregation && opts?.includeAggregation !== false) {
    out.push(chart.aggregation.endsWith(".") ? chart.aggregation : `${chart.aggregation}.`);
  }
  const rows = chart.rows ?? null;
  if (rows !== null && chart.shown !== null && chart.shown !== undefined && chart.shown < rows) out.push(`Shows ${chart.shown} of ${rows} rows.`);
  if (chart.partial) out.push(chart.rows_total ? `Drawn from the first ${rows ?? "few"} of ${chart.rows_total} rows.` : "The query returned only its first rows: this is of those rows.");
  if (chart.omitted) out.push(`${chart.omitted} smaller ${chart.omitted === 1 ? "series is" : "series are"} not drawn.`);
  if (chart.skipped) out.push(`${chart.skipped} ${chart.skipped === 1 ? "row has no value and is" : "rows have no value and are"} not counted.`);
  if (chart.trend) {
    const r = chart.trend.r;
    const strength = Math.abs(r) >= 0.7 ? "strongly" : Math.abs(r) >= 0.4 ? "moderately" : "weakly";
    out.push(`Fitted line: r = ${r.toFixed(2)} over ${chart.trend.n} points (${strength} ${r >= 0 ? "rising" : "falling"} together). That alone does not show one causes the other.`);
  }
  if (chart.open_period) out.push(`${dateLabel(chart.open_period)} is still in progress, so its figures are partial.`);
  if (chart.first_period) out.push(`${dateLabel(chart.first_period)} started before the period shown, so its figures are partial.`);
  if (chart.kind === "waterfall") out.push("Each bar starts where the one before ended; the last bar is the total.");
  if (chart.kind === "funnel") out.push("Each percentage is of the step before.");
  if (chart.currency && !["kpi", "pie", "donut"].includes(chart.kind)) out.push(`Amounts in ${chart.currency}.`);
  return out;
}

// a panel of a facet by the currency column (as charts._CURRENCY_COL names it) is in the
// currency its title codes; any other facet (a site or country code) keeps the chart's own
const ROW_PX = 24; // a horizontal bar's row, in the drawing's own units
const CURRENCY_COL = /(^|_)(currency|currency_code|ccy)$/i;
function panelCurrency(chart: AskChart, title: string) {
  return CURRENCY_COL.test(chart.spec?.facet ?? "") && /^[A-Z]{3}$/.test(title) ? title : chart.currency;
}

function Multiples({ chart, theme, onTip, fit = 0, onPointClick }: { chart: AskChart; theme: Theme; onTip: ReturnType<typeof useTip>; fit?: number; onPointClick?: (point: ChartPointSelection) => void }) {
  const panels = chart.panels ?? [];
  // KPI tiles per facet value; a panel named by a currency code shows its amounts in it
  if (chart.kind === "kpi") return (
    <div className="space-y-4">
      {panels.map((p) => (
        <div key={p.title}>
          <div className="text-[12px] font-medium">{p.title}</div>
          <Kpis chart={{ ...chart, labels: p.labels, series: p.series, panels: undefined, currency: panelCurrency(chart, p.title) }} theme={theme} />
        </div>
      ))}
    </div>
  );
  if (chart.kind === "pie" || chart.kind === "donut") return (
    <div className="grid grid-cols-1 gap-x-6 gap-y-4 sm:grid-cols-2">
      {panels.map((p) => (
        <div key={p.title}>
          <div className="text-[12px] font-medium">{p.title}</div>
          <Pie chart={{ ...chart, labels: p.labels, series: p.series, panels: undefined, currency: panelCurrency(chart, p.title) }} theme={theme} onTip={onTip} onPointClick={onPointClick} />
        </div>
      ))}
    </div>
  );
  // one shared scale: a waterfall's is of its running totals, not of its steps
  const range: [number, number] = chart.kind === "waterfall"
    ? panels.flatMap((p) => waterfall(p.labels.map((_, i) => p.series[0]?.values[i] ?? null))).reduce<[number, number]>(
        ([lo, hi], s) => [Math.min(lo, s.from, s.to), Math.max(hi, s.from, s.to)], [0, 0])
    : extent(panels.flatMap((p) => p.series));
  // panels by currency are never on one axis (400,000 USD would flatten 40,000 CAD); a
  // horizontal bar chart gives each label a row of its own, so names never overlap
  // panels of different measures (a ranking's second measure, ``rankingForm``) each have their own scale
  const byCurrency = CURRENCY_COL.test(chart.spec?.facet ?? "") || chart.spec?.facet === RANK_MEASURES;
  const rows = !!chart.spec?.horizontal;
  // each panel is drawn at the width it is shown at, so its 11 px labels stay 11 px on screen (a
  // 320-wide drawing shrunk into a half card made them ~6 px, 12-05 walk); two side by side only
  // when the box holds two of at least 260 px
  const twoUp = !rows && (fit === 0 || fit >= 2 * 260 + 24);
  const panelW = rows ? (fit || 560) : fit > 0 ? (twoUp ? Math.floor((fit - 24) / 2) : fit) : 320;
  return (
    <div className={cn("grid grid-cols-1 gap-x-6 gap-y-6", twoUp && "grid-cols-2")}>
      {panels.map((p) => (
        <div key={p.title}>
          <div className="text-[12px] font-medium">{p.title}</div>
          <Cartesian
            chart={{ ...chart, currency: panelCurrency(chart, p.title) }}
            labels={p.labels}
            series={p.series}
            theme={theme}
            // a row chart is drawn at its card's width, so its 11.5 px names stay 11.5 px on screen
            width={panelW}
            height={rows ? Math.max(170, 36 + p.labels.length * ROW_PX) : 170}
            range={byCurrency ? extent(p.series) : range}
            compact={!rows}
            onTip={onTip}
            onPointClick={onPointClick ? (pt) => onPointClick({ ...pt, label: `${p.title} · ${pt.label}` }) : undefined}
          />
        </div>
      ))}
    </div>
  );
}

/** One chart: its legend, the drawing of its kind with hover values, and its notes. */
/** The box's width when it is narrower than the chart's own (a phone), else 0: a line or bar
 * chart is drawn at that width so its labels keep their size (a 640-wide drawing shrunk to a
 * 370 px screen made 11 px labels 6 px). */
/** Quantize measured chart width and ignore <= 2px jitter or scrollbar flip-flop oscillations
 *  so ResizeObserver -> React state -> SVG height -> ResizeObserver can never loop on the main thread. */
function useFitWidth(box: React.RefObject<HTMLDivElement | null>): number {
  const [w, setW] = useState(0);
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    let rafId = 0;
    let lastCommitted = 0;
    let prevCommitted = 0;
    let burstCount = 0;
    let burstStart = 0;
    let lockedUntil = 0;

    const measure = (): number => {
      const raw = Math.round(el.getBoundingClientRect().width);
      if (raw <= 0) return 0;
      return Math.min(Math.max(raw, 300), 1400);
    };

    const commit = (next: number) => {
      if (next <= 0) return;
      if (lastCommitted > 0 && Math.abs(next - lastCommitted) <= 2) return;
      const now = typeof performance !== "undefined" ? performance.now() : Date.now();
      if (lockedUntil > now && Math.abs(next - lastCommitted) <= 24) return;
      if (now - burstStart > 300) {
        burstStart = now;
        burstCount = 0;
      }
      burstCount += 1;
      // Break A -> B -> A scrollbar/masonry flip-flop by settling on the narrower width
      if ((prevCommitted > 0 && next === prevCommitted && burstCount >= 2) || burstCount >= 5) {
        const stable = lastCommitted > 0 ? Math.min(lastCommitted, next) : next;
        lockedUntil = now + 500;
        if (stable !== lastCommitted) {
          prevCommitted = lastCommitted;
          lastCommitted = stable;
          setW(stable);
        }
        return;
      }
      prevCommitted = lastCommitted;
      lastCommitted = next;
      setW(next);
    };

    commit(measure());
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(() => {
      const next = measure();
      if (next <= 0 || (lastCommitted > 0 && Math.abs(next - lastCommitted) <= 2)) return;
      if (typeof window !== "undefined" && typeof window.requestAnimationFrame === "function") {
        if (rafId) window.cancelAnimationFrame(rafId);
        rafId = window.requestAnimationFrame(() => {
          rafId = 0;
          commit(measure());
        });
      } else {
        commit(next);
      }
    });
    ro.observe(el);
    return () => {
      if (rafId && typeof window !== "undefined" && typeof window.cancelAnimationFrame === "function") {
        window.cancelAnimationFrame(rafId);
      }
      ro.disconnect();
    };
  }, [box]);
  return w;
}

// charts already drawn in this visit: a chart animates in the first time only (not when a tile
// scrolls back into view or the page re-renders)
const DRAWN = new Set<string>();
function drawKey(chart: AskChart): string {
  let h = 5381;
  const panelText = chart.panels?.map((p) => `${p.title}:${p.labels.join(",")}`).join("|") ?? "";
  const orient = `${chart.spec?.horizontal ? "h" : ""}${chart.spec?.stacked ? "s" : ""}`;
  const text = `${chart.title}|${chart.kind}|${orient}|${chart.labels.join(",")}|${panelText}|${chart.series.map((s) => s.values.join(",")).join(";")}`;
  for (let i = 0; i < text.length; i++) h = ((h << 5) + h + text.charCodeAt(i)) | 0;
  return `${h}:${text.length}`;
}

const MONTH_NAMES = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
/** The facet name ``rankingForm`` gives the small multiples of a ranking's measures. */
const RANK_MEASURES = "measure";
const ORDERED_LABEL = /^(?:\d{4}(?:-\d{2}(?:-\d{2})?)?|\d{4}-?(?:Q[1-4]|W\d{1,2})|Q[1-4](?:\s+\d{4})?|W(?:eek)?\s*\d{1,2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*(?:\s+\d{4})?|\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*(?:\s+\d{4})?|-?\d+(?:\.\d+)?)$/i;

/** Whether an x axis is ordered (time, or numbers): only an ordered axis may carry a line. */
export function orderedAxis(labels: readonly string[]): boolean {
  return labels.length > 0 && labels.every((l) => ORDERED_LABEL.test(String(l).trim()));
}

/** A ranking across categories (suppliers, customers) drawn as people read one: horizontal bars,
 * sorted by the first measure, full names, each further measure as a small chart of its own in
 * the same order (never a line joining unrelated categories, never a second axis). A chart over
 * an ordered axis (time, numbers), a stack, a histogram, a waterfall or small multiples already
 * is left as drawn. */
export function rankingForm(c: AskChart): AskChart {
  const k = c.kind as string;
  if (!["bar", "line", "area", "combo"].includes(k) || c.panels?.length || c.spec?.stacked) return c;
  if (c.labels.length < 2 || orderedAxis(c.labels) || c.series.length === 0) return c;
  const lined = k !== "bar" || c.series.some((s) => s.axis === "right") || (c.spec?.y2?.length ?? 0) > 0;
  const longNames = c.labels.some((l) => String(l).length > 14) || c.labels.length > 8;
  if (!lined && !longNames && c.series.length === 1) return c;
  const first = c.series[0].values;
  const order = c.labels.map((_, i) => i).sort((a, b) => (Number(first[b] ?? -Infinity) - Number(first[a] ?? -Infinity)) || a - b);
  const labels = order.map((i) => c.labels[i]);
  const series = c.series.map((s) => ({ ...s, axis: undefined, values: order.map((i) => s.values[i] ?? null) }));
  const spec = { ...(c.spec ?? {}), kind: "bar", horizontal: true, y2: [] } as AskChart["spec"];
  if (series.length === 1) return { ...c, kind: "bar", labels, series, spec };
  return {
    ...c,
    kind: "bar",
    labels,
    series: [series[0]],
    spec: { ...spec, facet: RANK_MEASURES } as AskChart["spec"],
    panels: series.map((s) => ({ title: human(s.name), labels, series: [s] })),
  };
}

function monthNumbered(c: AskChart): boolean {
  const ls = c.labels ?? [];
  return ls.length > 1 && /month/i.test(String(c.x ?? "")) && ls.every((l) => /^(0?[1-9]|1[0-2])$/.test(String(l).trim()));
}

export function ChartView({
  chart: given,
  reference,
  threshold,
  peakExplained,
  onPointClick,
}: {
  chart: AskChart;
  reference?: ChartReference;
  threshold?: number;
  peakExplained?: boolean;
  onPointClick?: (point: ChartPointSelection) => void;
}) {
  // month numbers along a month axis ("01" … "12") read as month names
  const ranked = rankingForm(monthNumbered(given) ? { ...given, labels: given.labels.map((l) => MONTH_NAMES[Number(l) - 1]) } : given);
  // names as people say them ("P.R. Resources", not "P.R. Resources (CAD)")
  const chart = orderedAxis(ranked.labels) ? ranked : {
    ...ranked,
    labels: displayNames(ranked.labels),
    panels: ranked.panels?.map((p) => ({ ...p, labels: displayNames(p.labels) })),
  };
  const theme = useChartTheme();
  const [first] = useState(() => {
    if (typeof window === "undefined") return true;
    const k = drawKey(chart);
    const fresh = !DRAWN.has(k);
    DRAWN.add(k);
    return fresh;
  });
  const tip = useTip();
  const narrow = useFitWidth(tip.box);
  const numericValues = (chart.series ?? []).flatMap((s) => s.values.filter((v): v is number => typeof v === "number" && Number.isFinite(v)));
  const isAllZeroCartesian =
    !chart.panels?.length &&
    !["pie", "donut", "scatter", "heatmap", "table", "kpi", "funnel"].includes(chart.kind) &&
    numericValues.length >= 2 &&
    numericValues.every((v) => v === 0);

  let body: ReactNode;
  if (chart.panels?.length) body = <Multiples chart={chart} theme={theme} onTip={tip} fit={narrow} onPointClick={onPointClick} />;
  else if (chart.kind === "pie" || chart.kind === "donut") body = <Pie chart={chart} theme={theme} onTip={tip} fit={narrow} onPointClick={onPointClick} />;
  else if (chart.kind === "scatter") body = <Scatter chart={chart} theme={theme} onTip={tip} fit={narrow} onPointClick={onPointClick} />;
  else if (chart.kind === "heatmap") body = <Heatmap chart={chart} theme={theme} onTip={tip} onPointClick={onPointClick} />;
  else if (chart.kind === "table") body = <ColourTable chart={chart} theme={theme} />;
  else if (chart.kind === "kpi") body = <Kpis chart={chart} theme={theme} />;
  else if (chart.kind === "funnel") body = <Funnel chart={chart} theme={theme} onTip={tip} fit={narrow} onPointClick={onPointClick} />;
  else if (isAllZeroCartesian) {
    const firstLbl = chart.labels?.[0];
    const lastLbl = chart.labels?.[chart.labels.length - 1];
    const spanText = firstLbl && lastLbl && firstLbl !== lastLbl ? `${dateLabel(firstLbl)} – ${dateLabel(lastLbl)}` : `${numericValues.length} periods`;
    body = (
      <div className="flex min-h-[112px] flex-col items-center justify-center rounded-xl border border-border/70 bg-surface-2/50 px-4 py-6 text-center" data-testid="chart-all-zero">
        <span className="text-[20px] font-semibold tracking-tight text-fg tabular-nums">0 across all {chart.labels.length} periods</span>
        <span className="mt-1 text-[12.5px] text-muted">No non-zero events recorded ({spanText}).</span>
      </div>
    );
  } else {
    const isHorizontalCartesian =
      !!chart.spec?.horizontal &&
      chart.kind !== "line" &&
      chart.kind !== "area" &&
      chart.kind !== "combo" &&
      chart.kind !== "waterfall";
    body = (
      <Cartesian
        chart={chart}
        labels={chart.labels}
        series={chart.series}
        theme={theme}
        onTip={tip}
        onPointClick={onPointClick}
        reference={reference}
        threshold={threshold}
        peakExplained={peakExplained}
        range={readingsRange(chart, reference)}
        width={narrow || W}
        height={isHorizontalCartesian && chart.labels.length > 8 ? Math.min(520, Math.max(H, 40 + chart.labels.length * 28)) : H}
      />
    );
  }
  const notes = chartNotes(chart, { includeAggregation: false });
  return (
    <div className="min-w-0 space-y-1.5" data-chart-kind={chart.kind} data-draw={first ? "in" : undefined}>
      <Legend chart={chart} theme={theme} />
      {chart.aggregation && (
        <p className="text-[12px] text-muted" data-testid="chart-aggregation">{chart.aggregation}</p>
      )}
      <div ref={tip.box} className="relative min-w-0" onMouseLeave={tip.hide}>
        {body}
        <Tooltip tip={tip.tip} theme={theme} />
      </div>
      {notes.length > 0 && <p className="text-[12px] text-muted">{notes.join(" ")}</p>}
    </div>
  );
}
