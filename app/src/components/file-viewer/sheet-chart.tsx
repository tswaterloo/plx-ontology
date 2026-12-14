"use client";

import type { GridChartSeries } from "@/lib/api";

// Excel's default series colours (the Office theme's accents)
const ACCENTS = ["#4472C4", "#ED7D31", "#A5A5A5", "#FFC000", "#5B9BD5", "#70AD47", "#264478", "#9E480E"];

const num = (v: string) => {
  const n = Number(v);
  return Number.isFinite(n) ? n : 0;
};

function short(n: number): string {
  const a = Math.abs(n);
  if (a >= 1e9) return `${+(n / 1e9).toFixed(1)}B`;
  if (a >= 1e6) return `${+(n / 1e6).toFixed(1)}M`;
  if (a >= 1e4) return `${+(n / 1e3).toFixed(1)}K`;
  return `${+n.toFixed(2)}`;
}

/** A chart of a sheet drawn from the values the workbook caches for it, in its own box. */
export function SheetChart({
  title,
  kind,
  series,
  width,
  height,
}: {
  title: string;
  kind: string;
  series: GridChartSeries[];
  width: number;
  height: number;
}) {
  const colour = (s: GridChartSeries, i: number) => (s.color ? `#${s.color}` : ACCENTS[i % ACCENTS.length]);
  const titleH = title ? 24 : 6;
  const legendH = series.length > 1 || kind === "pie" || kind === "doughnut" ? 20 : 0;
  const box = { x: 44, y: titleH, w: Math.max(10, width - 56), h: Math.max(10, height - titleH - legendH - 22) };
  const cats = series[0]?.categories.length ? series[0].categories : (series[0]?.values ?? []).map((_, i) => `${i + 1}`);

  let body: React.ReactNode = null;
  if (kind === "pie" || kind === "doughnut") {
    const s = series[0];
    const vals = (s?.values ?? []).map((v) => Math.max(0, num(v)));
    const total = vals.reduce((a, b) => a + b, 0) || 1;
    const r = Math.min(box.w, box.h) / 2;
    const cx = width / 2;
    const cy = box.y + box.h / 2 + 8;
    let a0 = -Math.PI / 2;
    body = vals.map((v, i) => {
      const a1 = a0 + (v / total) * Math.PI * 2;
      const large = a1 - a0 > Math.PI ? 1 : 0;
      const p = (a: number, rr: number) => `${cx + rr * Math.cos(a)},${cy + rr * Math.sin(a)}`;
      const inner = kind === "doughnut" ? r * 0.55 : 0;
      const d = inner
        ? `M${p(a0, r)} A${r},${r} 0 ${large} 1 ${p(a1, r)} L${p(a1, inner)} A${inner},${inner} 0 ${large} 0 ${p(a0, inner)} Z`
        : `M${cx},${cy} L${p(a0, r)} A${r},${r} 0 ${large} 1 ${p(a1, r)} Z`;
      a0 = a1;
      return <path key={i} d={d} fill={ACCENTS[i % ACCENTS.length]} stroke="#fff" strokeWidth={1} />;
    });
  } else {
    const stacked = series.some((s) => s.stacked);
    const sums = cats.map((_, i) => series.reduce((a, s) => a + num(s.values[i] ?? "0"), 0));
    const all = stacked ? sums : series.flatMap((s) => s.values.map(num));
    const max = Math.max(0, ...all);
    const min = Math.min(0, ...all);
    const span = max - min || 1;
    const horizontal = kind === "bar";
    const scale = (v: number) => ((v - min) / span) * (horizontal ? box.w : box.h);
    const zero = scale(0);
    const band = (horizontal ? box.h : box.w) / Math.max(1, cats.length);
    const ticks = [min, min + span / 2, max];
    const axis = ticks.map((t, i) =>
      horizontal ? (
        <text key={i} x={box.x + scale(t)} y={box.y + box.h + 14} fontSize={10} textAnchor="middle" fill="#595959">
          {short(t)}
        </text>
      ) : (
        <g key={i}>
          <line x1={box.x} x2={box.x + box.w} y1={box.y + box.h - scale(t)} y2={box.y + box.h - scale(t)} stroke="#D9D9D9" />
          <text x={box.x - 4} y={box.y + box.h - scale(t) + 3} fontSize={10} textAnchor="end" fill="#595959">
            {short(t)}
          </text>
        </g>
      ),
    );
    const labels = cats.map((c, i) =>
      horizontal ? (
        <text key={i} x={box.x - 4} y={box.y + band * (i + 0.5) + 3} fontSize={10} textAnchor="end" fill="#595959">
          {c.slice(0, 12)}
        </text>
      ) : (
        <text key={i} x={box.x + band * (i + 0.5)} y={box.y + box.h + 14} fontSize={10} textAnchor="middle" fill="#595959">
          {c.slice(0, 12)}
        </text>
      ),
    );
    let marks: React.ReactNode[] = [];
    if (kind === "line" || kind === "area" || kind === "scatter" || kind === "radar") {
      marks = series.map((s, si) => {
        const pts = s.values.map((v, i) => `${box.x + band * (i + 0.5)},${box.y + box.h - scale(num(v))}`);
        if (kind === "area") {
          const base = `${box.x + band * (s.values.length - 0.5)},${box.y + box.h - zero} ${box.x + band * 0.5},${box.y + box.h - zero}`;
          return <polygon key={si} points={`${pts.join(" ")} ${base}`} fill={colour(s, si)} fillOpacity={0.6} />;
        }
        return kind === "scatter" ? (
          <g key={si}>
            {pts.map((p, i) => {
              const [x, y] = p.split(",").map(Number);
              return <circle key={i} cx={x} cy={y} r={3} fill={colour(s, si)} />;
            })}
          </g>
        ) : (
          <polyline key={si} points={pts.join(" ")} fill="none" stroke={colour(s, si)} strokeWidth={2} />
        );
      });
    } else {
      const per = stacked ? 1 : Math.max(1, series.length);
      const barW = (band * 0.7) / per;
      const base = cats.map(() => 0);
      marks = series.flatMap((s, si) =>
        s.values.map((v, i) => {
          const val = num(v);
          const from = stacked ? base[i] : 0;
          if (stacked) base[i] += val;
          const a = scale(from);
          const b = scale(from + val);
          const lo = Math.min(a, b);
          const len = Math.abs(b - a);
          const off = band * 0.15 + (stacked ? 0 : si * barW);
          return horizontal ? (
            <rect key={`${si}-${i}`} x={box.x + lo} y={box.y + band * i + off} width={len} height={barW} fill={colour(s, si)} />
          ) : (
            <rect key={`${si}-${i}`} x={box.x + band * i + off} y={box.y + box.h - lo - len} width={barW} height={len} fill={colour(s, si)} />
          );
        }),
      );
    }
    body = (
      <>
        {axis}
        {marks}
        {labels}
      </>
    );
  }
  const legend =
    kind === "pie" || kind === "doughnut"
      ? cats.map((c, i) => ({ name: c, fill: ACCENTS[i % ACCENTS.length] }))
      : series.map((s, i) => ({ name: s.name || `Series ${i + 1}`, fill: colour(s, i) }));
  return (
    <svg width={width} height={height} viewBox={`0 0 ${width} ${height}`} role="img" aria-label={title || "Chart"} data-testid="sheet-chart" style={{ background: "#fff", border: "1px solid #D9D9D9" }}>
      {title && (
        <text x={width / 2} y={17} fontSize={13} textAnchor="middle" fill="#404040" fontFamily="Calibri, Carlito, Arial, sans-serif">
          {title}
        </text>
      )}
      {body}
      {legendH > 0 &&
        legend.slice(0, 12).map((l, i) => (
          <g key={i} transform={`translate(${8 + i * Math.max(60, (width - 16) / Math.max(1, Math.min(12, legend.length)))},${height - 8})`}>
            <rect y={-8} width={8} height={8} fill={l.fill} />
            <text x={11} fontSize={10} fill="#595959">
              {l.name.slice(0, 14)}
            </text>
          </g>
        ))}
    </svg>
  );
}
