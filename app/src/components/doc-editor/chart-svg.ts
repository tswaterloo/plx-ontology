// A chart drawn from the file's own cached values (operating/office_look.read_chart): bars and
// columns (clustered, stacked, 100%), lines, areas, pies and doughnuts, with the chart's own
// colours, category order, value range and number format. A kind this does not draw is named
// in a plain box instead of being drawn as something else. The drawing is SVG presentation
// attributes only (the app's content security policy refuses style attributes).
import type { Chart } from "./model";

const NS = "http://www.w3.org/2000/svg";
const FALLBACK = "#7f8c8d";

function svgEl(tag: string, attrs: Record<string, string | number>, text?: string): SVGElement {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, String(v));
  if (text !== undefined) e.textContent = text;
  return e;
}

/** A value written as the chart's number format says (its first section: literal text, digit
 * grouping, decimals, a percent); a format it does not read writes the number plainly. */
export function formatValue(v: number, code: string | null): string {
  const plain = () => v.toLocaleString("en-US", { maximumFractionDigits: Math.abs(v) < 10 ? 2 : 0 });
  if (!code || code === "General") return plain();
  const section = code.split(";")[0];
  const literal: string[] = [];
  // each literal (quoted text, an escaped character, a [colour] or [condition]) set aside as one
  // private-use character, so nothing in it reads as part of the number pattern
  const pattern = section.replace(/"([^"]*)"|\\(.)|\[[^\]]*\]/g, (_m, quoted: string | undefined, escaped: string | undefined) => {
    literal.push(quoted ?? escaped ?? "");
    return String.fromCharCode(0xe000 + literal.length - 1);
  });
  const num = /[#0][#0,]*(?:\.[0#]+)?%?/.exec(pattern);
  if (!num) return plain();
  const spec = num[0];
  const pct = spec.endsWith("%");
  const decimals = spec.includes(".") ? spec.split(".")[1].replace("%", "").length : 0;
  const grouping = spec.includes(",");
  const value = pct ? v * 100 : v;
  const body = Math.abs(value).toLocaleString("en-US", { minimumFractionDigits: decimals, maximumFractionDigits: decimals, useGrouping: grouping });
  const restore = (s: string) => s.replace(/[_*]./g, "").replace(/[\ue000-\uf8ff]/g, (c) => literal[c.charCodeAt(0) - 0xe000] ?? "");
  const before = restore(pattern.slice(0, num.index));
  const after = restore(pattern.slice(num.index + spec.length));
  return `${value < 0 ? "-" : ""}${before}${body}${pct ? "%" : ""}${after}`;
}

/** A round axis top above `max` (1, 2 or 5 times a power of ten). */
function niceMax(max: number): number {
  if (max <= 0) return 1;
  const p = 10 ** Math.floor(Math.log10(max));
  for (const m of [1, 2, 2.5, 5, 10]) if (m * p >= max) return m * p;
  return 10 * p;
}

function textWidth(s: string, size: number): number {
  return s.length * size * 0.55;
}

function clip(s: string, room: number, size: number): string {
  if (textWidth(s, size) <= room) return s;
  const n = Math.max(1, Math.floor(room / (size * 0.55)) - 1);
  return `${s.slice(0, n)}…`;
}

/** The chart as an SVG drawn in a `w` x `h` point box. */
export function chartSvg(chart: Chart, w: number, h: number): SVGElement {
  const svg = svgEl("svg", { viewBox: `0 0 ${w} ${h}`, width: "100%", height: "100%", role: "img", "aria-label": chart.title ? `Chart: ${chart.title}` : `A ${chart.kind} chart`, preserveAspectRatio: "none" });
  const size = Math.max(6, Math.min(11, h / 24));
  const ink = "#374151";
  let top = 6;
  if (chart.title) {
    svg.append(svgEl("text", { x: w / 2, y: top + size * 1.2, "text-anchor": "middle", "font-size": size * 1.25, "font-weight": 600, fill: ink }, chart.title));
    top += size * 2;
  }
  if (!chart.drawn || !chart.series.length) {
    svg.append(svgEl("rect", { x: 0.5, y: 0.5, width: w - 1, height: h - 1, fill: "#f8fafc", stroke: "#cbd5e1" }));
    svg.append(svgEl("text", { x: w / 2, y: h / 2, "text-anchor": "middle", "font-size": size, fill: ink }, `A ${chart.kind} chart, kept in the file (not drawn here)`));
    return svg;
  }
  const series = chart.series;
  const cats = chart.categories;
  const legend = chart.legend && (series.length > 1 || chart.kind === "pie" || chart.kind === "doughnut");
  const bottomRoom = legend ? size * 2.2 : 0;

  if (chart.kind === "pie" || chart.kind === "doughnut") {
    const s = series[0];
    const total = s.values.reduce<number>((a, v) => a + Math.max(0, v ?? 0), 0) || 1;
    const r = Math.max(4, Math.min(w, h - top - bottomRoom) / 2 - size);
    const cx = w / 2, cy = top + (h - top - bottomRoom) / 2;
    let a0 = -Math.PI / 2;
    const colors = cats.map((_, i) => s.points?.find((p) => p.i === i)?.color ?? s.color ?? FALLBACK);
    s.values.forEach((v, i) => {
      const part = Math.max(0, v ?? 0) / total;
      if (part <= 0) return;
      const a1 = a0 + part * Math.PI * 2;
      const large = a1 - a0 > Math.PI ? 1 : 0;
      const p = (a: number, rr: number) => `${cx + rr * Math.cos(a)} ${cy + rr * Math.sin(a)}`;
      const d = part >= 0.9999 ? `M ${p(0, r)} A ${r} ${r} 0 1 1 ${p(Math.PI, r)} A ${r} ${r} 0 1 1 ${p(0, r)} Z` : `M ${cx} ${cy} L ${p(a0, r)} A ${r} ${r} 0 ${large} 1 ${p(a1, r)} Z`;
      svg.append(svgEl("path", { d, fill: colors[i], stroke: "#fff", "stroke-width": 1 }));
      if (chart.labels) {
        const mid = (a0 + a1) / 2;
        svg.append(svgEl("text", { x: cx + r * 0.65 * Math.cos(mid), y: cy + r * 0.65 * Math.sin(mid) + size / 3, "text-anchor": "middle", "font-size": size, fill: "#fff" }, formatValue(v ?? 0, chart.format)));
      }
      a0 = a1;
    });
    if (chart.kind === "doughnut") svg.append(svgEl("circle", { cx, cy, r: r * 0.5, fill: "#fff" }));
    if (legend) drawLegend(svg, cats.map((c, i) => ({ name: c, color: colors[i] })), w, h, size, ink);
    return svg;
  }

  const horizontal = chart.kind === "bar" && chart.dir === "bar";
  const stacked = chart.grouping === "stacked" || chart.grouping === "percentStacked";
  const percent = chart.grouping === "percentStacked";
  const n = Math.max(cats.length, ...series.map((s) => s.values.length));
  const totals = Array.from({ length: n }, (_, i) => series.reduce((a, s) => a + Math.abs(s.values[i] ?? 0), 0) || 1);
  const val = (s: number, i: number) => {
    const v = series[s].values[i] ?? 0;
    return percent ? v / totals[i] : v;
  };
  let hi = 0, lo = 0;
  for (let i = 0; i < n; i++) {
    if (stacked && chart.kind !== "line") {
      let pos = 0, neg = 0;
      series.forEach((_, s) => { const v = val(s, i); if (v >= 0) pos += v; else neg += v; });
      hi = Math.max(hi, pos); lo = Math.min(lo, neg);
    } else series.forEach((_, s) => { hi = Math.max(hi, val(s, i)); lo = Math.min(lo, val(s, i)); });
  }
  const vmax = chart.axis.val?.max ?? (percent ? 1 : niceMax(hi));
  const vmin = chart.axis.val?.min ?? (lo < 0 ? -niceMax(-lo) : 0);
  const span = vmax - vmin || 1;
  const fmt = (v: number) => (percent ? `${Math.round(v * 100)}%` : formatValue(v, chart.format));
  const catLabels = cats.map((c) => c ?? "");
  const labelRoom = horizontal ? Math.min(w * 0.38, Math.max(...catLabels.map((c) => textWidth(c, size))) + size) : 0;
  const left = (horizontal ? labelRoom : textWidth(fmt(vmax), size) + size) + 4;
  const right = chart.labels && horizontal ? textWidth(fmt(hi), size) + size : size;
  const bottom = (horizontal ? size * 1.8 : size * 2.2) + bottomRoom;
  const pw = Math.max(10, w - left - right), ph = Math.max(10, h - top - bottom);
  const reverseCats = chart.axis.cat?.reverse ? !horizontal : horizontal;   // a bar chart lists its first category at the foot unless reversed
  const catIndex = (i: number) => (reverseCats ? n - 1 - i : i);
  const scale = (v: number) => ((v - vmin) / span) * (horizontal ? pw : ph);
  // gridlines and value labels
  for (let k = 0; k <= 4; k++) {
    const v = vmin + (span * k) / 4;
    if (horizontal) {
      const x = left + scale(v);
      svg.append(svgEl("line", { x1: x, x2: x, y1: top, y2: top + ph, stroke: "#e5e7eb", "stroke-width": 0.75 }));
      if (!chart.axis.val?.hidden) svg.append(svgEl("text", { x, y: top + ph + size * 1.3, "text-anchor": "middle", "font-size": size * 0.9, fill: ink }, fmt(v)));
    } else {
      const y = top + ph - scale(v);
      svg.append(svgEl("line", { x1: left, x2: left + pw, y1: y, y2: y, stroke: "#e5e7eb", "stroke-width": 0.75 }));
      if (!chart.axis.val?.hidden) svg.append(svgEl("text", { x: left - 4, y: y + size / 3, "text-anchor": "end", "font-size": size * 0.9, fill: ink }, fmt(v)));
    }
  }
  const band = (horizontal ? ph : pw) / Math.max(1, n);
  // category labels
  for (let i = 0; i < n; i++) {
    const at = catIndex(i) * band + band / 2;
    if (chart.axis.cat?.hidden) continue;
    if (horizontal) svg.append(svgEl("text", { x: left - 4, y: top + at + size / 3, "text-anchor": "end", "font-size": size, fill: ink }, clip(catLabels[i] ?? "", labelRoom - size, size)));
    else svg.append(svgEl("text", { x: left + at, y: top + ph + size * 1.3, "text-anchor": "middle", "font-size": size, fill: ink }, clip(catLabels[i] ?? "", band, size)));
  }
  const zero = scale(Math.max(vmin, Math.min(0, vmax)));
  if (chart.kind === "line" || chart.kind === "area") {
    series.forEach((s, si) => {
      const pts = Array.from({ length: n }, (_, i) => {
        const at = catIndex(i) * band + band / 2;
        const v = stacked ? series.slice(0, si + 1).reduce((a, _x, k) => a + val(k, i), 0) : val(si, i);
        return [left + at, top + ph - scale(v)] as const;
      });
      const color = s.color ?? FALLBACK;
      if (chart.kind === "area") {
        const d = `M ${pts[0][0]} ${top + ph - zero} ${pts.map((p) => `L ${p[0]} ${p[1]}`).join(" ")} L ${pts[pts.length - 1][0]} ${top + ph - zero} Z`;
        svg.append(svgEl("path", { d, fill: color, "fill-opacity": 0.6, stroke: color }));
      } else {
        svg.append(svgEl("polyline", { points: pts.map((p) => p.join(",")).join(" "), fill: "none", stroke: color, "stroke-width": 2 }));
        for (const p of pts) svg.append(svgEl("circle", { cx: p[0], cy: p[1], r: 2.5, fill: color }));
      }
      if (chart.labels) pts.forEach((p, i) => svg.append(svgEl("text", { x: p[0], y: p[1] - size * 0.6, "text-anchor": "middle", "font-size": size * 0.9, fill: ink }, fmt(val(si, i)))));
    });
  } else {
    const groups = stacked ? 1 : series.length;
    const thick = (band * 0.7) / groups;
    for (let i = 0; i < n; i++) {
      let pos = 0, neg = 0;
      series.forEach((s, si) => {
        const v = val(si, i);
        const color = s.points?.find((p) => p.i === i)?.color ?? s.color ?? FALLBACK;
        const from = stacked ? (v >= 0 ? pos : neg) : 0;
        const to = from + v;
        if (stacked) { if (v >= 0) pos = to; else neg = to; }
        const a = scale(Math.min(from, to)), b = scale(Math.max(from, to));
        const off = catIndex(i) * band + band * 0.15 + (stacked ? 0 : si * thick);
        if (horizontal) {
          svg.append(svgEl("rect", { x: left + a, y: top + off, width: Math.max(0.5, b - a), height: thick, fill: color }));
          if (chart.labels && !stacked) svg.append(svgEl("text", { x: left + b + 3, y: top + off + thick / 2 + size / 3, "font-size": size * 0.9, fill: ink }, fmt(series[si].values[i] ?? 0)));
        } else {
          svg.append(svgEl("rect", { x: left + off, y: top + ph - b, width: thick, height: Math.max(0.5, b - a), fill: color }));
          if (chart.labels && !stacked) svg.append(svgEl("text", { x: left + off + thick / 2, y: top + ph - b - 3, "text-anchor": "middle", "font-size": size * 0.9, fill: ink }, fmt(series[si].values[i] ?? 0)));
        }
      });
    }
  }
  svg.append(svgEl("line", horizontal ? { x1: left + zero, x2: left + zero, y1: top, y2: top + ph, stroke: "#9ca3af" } : { x1: left, x2: left + pw, y1: top + ph - zero, y2: top + ph - zero, stroke: "#9ca3af" }));
  if (legend) drawLegend(svg, series.map((s) => ({ name: s.name || "Series", color: s.color ?? FALLBACK })), w, h, size, ink);
  return svg;
}

function drawLegend(svg: SVGElement, keys: { name: string; color: string }[], w: number, h: number, size: number, ink: string) {
  const widths = keys.map((k) => textWidth(k.name, size) + size * 2);
  let x = Math.max(4, (w - widths.reduce((a, b) => a + b, 0)) / 2);
  const y = h - size * 0.9;
  keys.forEach((k, i) => {
    svg.append(svgEl("rect", { x, y: y - size * 0.75, width: size * 0.8, height: size * 0.8, fill: k.color }));
    svg.append(svgEl("text", { x: x + size * 1.1, y, "font-size": size, fill: ink }, k.name));
    x += widths[i];
  });
}
