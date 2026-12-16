"use client";

import type { GridChartSeries } from "@/lib/api";

// Excel's default series colours (the Office theme's accents)
const ACCENTS = ["#4472C4", "#ED7D31", "#A5A5A5", "#FFC000", "#5B9BD5", "#70AD47", "#264478", "#9E480E"];
const INK = "#404040";
const MUTED = "#595959";
const RULE = "#E3E3E3";
const FONT = "Calibri, Carlito, 'Segoe UI', system-ui, sans-serif";
const LABEL = 11;
const LEG = 10.5;
const LINE = 1.15;

const num = (v: string) => {
  const n = Number(v);
  return Number.isFinite(n) ? n : 0;
};

/** Width of ``text`` at ``size`` px, measured by the page's canvas where there is one. */
let measurer: CanvasRenderingContext2D | null | undefined;
export function textWidth(text: string, size = LABEL): number {
  if (measurer === undefined) {
    try {
      // jsdom has no canvas (it logs one when asked): the estimate below serves there
      measurer = typeof document !== "undefined" && !/jsdom/i.test(navigator.userAgent) ? document.createElement("canvas").getContext("2d") : null;
    } catch {
      measurer = null;
    }
  }
  if (measurer) {
    measurer.font = `${size}px ${FONT}`;
    const w = measurer.measureText(text).width;
    if (w > 0) return w;
  }
  return text.length * size * 0.55;
}

/** A number as an Excel number format prints it (its first section: percent, decimals,
 *  grouping, thousands scaling by trailing commas, a literal prefix or suffix); no format:
 *  grouped, compact past ten thousand when ``compact``. */
export function formatValue(n: number, code = "", compact = false): string {
  const section = (code.split(";")[n < 0 && code.includes(";") ? 1 : 0] || "").trim();
  if (!section || /^general$/i.test(section)) {
    const a = Math.abs(n);
    if (compact && a >= 1e9) return `${+(n / 1e9).toFixed(1)}B`;
    if (compact && a >= 1e6) return `${+(n / 1e6).toFixed(1)}M`;
    if (compact && a >= 1e4) return `${+(n / 1e3).toFixed(1)}K`;
    return n.toLocaleString("en-US", { maximumFractionDigits: a >= 100 ? 0 : 2 });
  }
  const literal = (s: string) => s.replace(/"([^"]*)"/g, "$1").replace(/\\(.)/g, "$1").replace(/[_*]./g, "").replace(/\[[^\]]*\]/g, "");
  const m = /[#0?][#0?,.]*%?/.exec(section.replace(/"[^"]*"/g, (q) => " ".repeat(q.length)));
  if (!m) return literal(section);
  const body = m[0];
  const prefix = literal(section.slice(0, m.index));
  const suffix = literal(section.slice(m.index + body.length));
  const percent = body.endsWith("%");
  const core = body.replace(/%$/, "");
  const scale = (/,+$/.exec(core)?.[0].length ?? 0);
  const digits = core.replace(/,+$/, "");
  const decimals = (digits.split(".")[1] ?? "").replace(/[^0?#]/g, "").length;
  let v = percent ? n * 100 : n / Math.pow(1000, scale);
  if (n < 0 && code.includes(";")) v = Math.abs(v);
  const text = v.toLocaleString("en-US", {
    minimumFractionDigits: (digits.split(".")[1] ?? "").replace(/[^0]/g, "").length,
    maximumFractionDigits: decimals,
    useGrouping: digits.includes(","),
  });
  return `${prefix}${text}${percent ? "%" : ""}${suffix}`;
}

/** Round ticks covering [lo, hi]: steps of 1, 2 or 5 times a power of ten. */
export function niceTicks(lo: number, hi: number, most = 6): number[] {
  if (lo === hi) hi = lo + 1;
  const raw = (hi - lo) / Math.max(1, most - 1);
  const pow = Math.pow(10, Math.floor(Math.log10(raw)));
  const step = [1, 2, 2.5, 5, 10].map((k) => k * pow).find((s) => s >= raw) ?? 10 * pow;
  const first = Math.floor(lo / step) * step;
  const out: number[] = [];
  for (let t = first; t <= hi + step * 1e-9; t += step) out.push(Math.round(t / step) * step);
  if (out[out.length - 1] < hi) out.push(out[out.length - 1] + step);
  return out;
}

/** ``text`` wrapped at spaces into lines of at most ``width`` px, whole: a word wider than a
 *  line is broken between its letters, never dropped or ended in an ellipsis. */
export function wrapWhole(text: string, width: number, size = LABEL): string[] {
  const lines: string[] = [];
  let line = "";
  const push = (w: string) => {
    // a word wider than the line: as many of its letters per line as fit (at least one)
    let rest = w;
    while (textWidth(rest, size) > width && rest.length > 1) {
      let k = rest.length - 1;
      while (k > 1 && textWidth(rest.slice(0, k), size) > width) k--;
      lines.push(rest.slice(0, k));
      rest = rest.slice(k);
    }
    return rest;
  };
  for (const w of text.split(/\s+/).filter(Boolean)) {
    const next = line ? `${line} ${w}` : w;
    if (textWidth(next, size) <= width) line = next;
    else {
      if (line) lines.push(line);
      line = push(w);
    }
  }
  if (line || lines.length === 0) lines.push(line);
  return lines;
}

/** ``text`` whole in ``width`` px: at ``size`` when it wraps into at most ``lines`` lines,
 *  else at the largest size down to ``least`` that does; past that at ``least`` in as many
 *  lines as it takes (the label stays whole; it is never cut). */
export function fitWhole(text: string, width: number, lines: number, size = LABEL, least = 8): { lines: string[]; size: number } {
  for (let s = size; s >= least; s -= 0.5) {
    const got = wrapWhole(text, width, s);
    if (got.length <= Math.max(1, lines)) return { lines: got, size: s };
  }
  return { lines: wrapWhole(text, width, least), size: least };
}

export interface ChartDress {
  /** the category axis runs maxMin (a bar chart's first category on top) */
  reverse?: boolean;
  /** each axis drawn (false: deleted in the workbook, as Excel hides it) */
  axes?: { category: boolean; value: boolean };
  /** the value axis's Excel number format */
  value_format?: string;
  /** value labels on the points */
  data_labels?: boolean;
  /** where the legend sits (r, b, t, l); null: the chart has none; absent: not said */
  legend?: string | null;
}

/** A chart of a sheet drawn from the values the workbook caches for it, in its own box, as
 *  Excel draws it: its title, axes, number format, labels and legend as the chart says.
 *  Every label is shown whole: measured and given the room it needs (wrapped, turned, or in
 *  smaller type when the chart is small), never cut or ended in an ellipsis, and a legend
 *  wraps onto more rows rather than leaving a series out. */
export function SheetChart({
  title,
  kind,
  series,
  width,
  height,
  dress = {},
}: {
  title: string;
  kind: string;
  series: GridChartSeries[];
  width: number;
  height: number;
  dress?: ChartDress;
}) {
  const colour = (s: GridChartSeries, i: number) => (s.color ? `#${s.color}` : ACCENTS[i % ACCENTS.length]);
  const round = kind === "pie" || kind === "doughnut";
  const cats = series[0]?.categories.length ? series[0].categories : (series[0]?.values ?? []).map((_, i) => `${i + 1}`);
  const legendItems = round
    ? cats.map((c, i) => ({ name: c, fill: ACCENTS[i % ACCENTS.length] }))
    : series.map((s, i) => ({ name: s.name || `Series ${i + 1}`, fill: colour(s, i) }));
  const showLegend = dress.legend === undefined ? series.length > 1 || round : dress.legend !== null;
  const legendRight = showLegend && (dress.legend === "r" || dress.legend === "l");
  const pad = 12;
  // the title, whole: in up to two lines, smaller type before a third
  const titleFit = title ? fitWhole(title, width - 24, 2, 13.5, 10) : null;
  const titleH = titleFit ? 12 + titleFit.lines.length * titleFit.size * LINE + 4 : 10;
  // the legend at the right: each name wrapped in its column; under the chart: rows of items,
  // as many rows as the names need
  const legendW = legendRight ? Math.min(width * 0.35, Math.max(...legendItems.map((l) => textWidth(l.name, LEG))) + 26) : 0;
  const legendCol = legendRight ? legendItems.map((l) => ({ ...l, ...fitWhole(l.name, legendW - 20, 2, LEG, 8) })) : [];
  const legendRows: { name: string; fill: string; lines: string[]; w: number }[][] = [];
  if (showLegend && !legendRight) {
    const avail = width - pad * 2;
    let row: (typeof legendRows)[number] = [];
    let used = 0;
    for (const l of legendItems) {
      const lines = wrapWhole(l.name, avail - 24, LEG);
      const w = Math.max(...lines.map((x) => textWidth(x, LEG))) + 24;
      if (row.length && used + w > avail) {
        legendRows.push(row);
        row = [];
        used = 0;
      }
      row.push({ ...l, lines, w });
      used += w;
    }
    if (row.length) legendRows.push(row);
  }
  const rowH = (r: (typeof legendRows)[number]) => Math.max(...r.map((l) => l.lines.length)) * LEG * LINE + 4;
  const legendH = legendRows.length ? legendRows.reduce((a, r) => a + rowH(r), 0) + 6 : 0;
  const axes = dress.axes ?? { category: true, value: true };
  const fmt = dress.value_format ?? "";

  let body: React.ReactNode = null;
  if (round) {
    const s = series[0];
    const vals = (s?.values ?? []).map((v) => Math.max(0, num(v)));
    const total = vals.reduce((a, b) => a + b, 0) || 1;
    const areaW = width - legendW - pad * 2;
    const areaH = height - titleH - legendH - pad;
    const r = Math.max(10, Math.min(areaW, areaH) / 2 - 4);
    const cx = pad + areaW / 2;
    const cy = titleH + areaH / 2;
    let a0 = -Math.PI / 2;
    body = vals.map((v, i) => {
      const a1 = a0 + (v / total) * Math.PI * 2;
      const large = a1 - a0 > Math.PI ? 1 : 0;
      const p = (a: number, rr: number) => `${cx + rr * Math.cos(a)},${cy + rr * Math.sin(a)}`;
      const inner = kind === "doughnut" ? r * 0.55 : 0;
      const d = inner
        ? `M${p(a0, r)} A${r},${r} 0 ${large} 1 ${p(a1, r)} L${p(a1, inner)} A${inner},${inner} 0 ${large} 0 ${p(a0, inner)} Z`
        : `M${cx},${cy} L${p(a0, r)} A${r},${r} 0 ${large} 1 ${p(a1, r)} Z`;
      const mid = (a0 + a1) / 2;
      const share = v / total;
      const at = (inner ? (r + inner) / 2 : r * 0.62);
      a0 = a1;
      return (
        <g key={i}>
          <path d={d} fill={ACCENTS[i % ACCENTS.length]} stroke="#fff" strokeWidth={1.5}>
            <title>{`${cats[i] ?? ""}: ${formatValue(v, fmt)} (${(share * 100).toFixed(1)}%)`}</title>
          </path>
          {share >= 0.05 && (
            <text x={cx + at * Math.cos(mid)} y={cy + at * Math.sin(mid) + 4} fontSize={10.5} textAnchor="middle" fill="#fff" fontWeight={600}>
              {dress.data_labels ? formatValue(v, fmt) : `${Math.round(share * 100)}%`}
            </text>
          )}
        </g>
      );
    });
  } else {
    const stacked = series.some((s) => s.stacked);
    const sums = cats.map((_, i) => series.reduce((a, s) => a + num(s.values[i] ?? "0"), 0));
    const all = stacked ? sums : series.flatMap((s) => s.values.map(num));
    const horizontal = kind === "bar";
    // about one tick per 90 px across a bar chart, per 45 px up a column or line chart
    const most = Math.max(3, Math.min(8, Math.floor(horizontal ? width / 90 : height / 45)));
    const ticks = niceTicks(Math.min(0, ...all), Math.max(0, ...all), most);
    const min = ticks[0];
    const max = ticks[ticks.length - 1];
    const span = max - min || 1;
    const tickText = ticks.map((t) => formatValue(t, fmt, !fmt));
    const labelText = (v: number) => formatValue(v, fmt);
    const widest = (xs: string[], size = LABEL) => Math.max(0, ...xs.map((x) => textWidth(x, size)));
    const top = titleH;
    const bottomLegend = legendH;
    let body2: React.ReactNode[] = [];
    if (horizontal) {
      // category names on the left, whole: as wide as they need up to 45% of the chart, wrapped
      // in the lines their band holds; when they still do not fit, smaller type and up to 60%
      const room = width - legendW - pad * 2;
      const tickHalf = axes.value ? widest(tickText, 10) / 2 + 2 : 0;
      const endRoom = Math.max(dress.data_labels ? widest(series.flatMap((s) => s.values.map((v) => labelText(num(v)))), 10.5) + 8 : 6, tickHalf);
      const axisH = axes.value ? 20 : 4;
      const boxH = Math.max(20, height - top - axisH - bottomLegend - 6);
      const band = boxH / Math.max(1, cats.length);
      const start = band < 14 ? Math.max(8, band * 0.8) : LABEL;
      const holds = Math.max(1, Math.floor(band / (start * LINE)));
      const place = (g: number) => cats.map((c) => fitWhole(c, Math.max(8, g - 8), holds, start, 7));
      let gutter = axes.category ? Math.min(widest(cats, start) + 10, (room - endRoom) * 0.45) : 0;
      let names = axes.category ? place(gutter) : [];
      if (names.some((n) => n.lines.length > holds)) {
        gutter = Math.min(widest(cats, 7) + 10, (room - endRoom) * 0.6);
        names = place(gutter);
      }
      const box = { x: pad + gutter, y: top, w: Math.max(20, room - gutter - endRoom), h: boxH };
      const scale = (v: number) => ((v - min) / span) * box.w;
      // Excel draws the first category at the bottom unless the axis runs maxMin
      const slot = (i: number) => (dress.reverse ? i : cats.length - 1 - i);
      const per = stacked ? 1 : Math.max(1, series.length);
      const barH = Math.max(1, (band * 0.68) / per);
      body2 = [
        ...ticks.map((t, i) => (
          <g key={`t${i}`}>
            <line x1={box.x + scale(t)} x2={box.x + scale(t)} y1={box.y} y2={box.y + box.h} stroke={t === 0 ? "#BFBFBF" : RULE} />
            {axes.value && (
              <text x={box.x + scale(t)} y={box.y + box.h + 14} fontSize={10} textAnchor="middle" fill={MUTED}>
                {tickText[i]}
              </text>
            )}
          </g>
        )),
        ...(axes.category
          ? cats.map((c, i) => {
              const { lines, size } = names[i];
              const cy = box.y + band * (slot(i) + 0.5);
              return (
                <text key={`c${i}`} x={box.x - 6} y={cy - ((lines.length - 1) * size * LINE) / 2 + size * 0.36} fontSize={size} textAnchor="end" fill={MUTED}>
                  <title>{c}</title>
                  {lines.map((l, k) => (
                    <tspan key={k} x={box.x - 6} dy={k === 0 ? 0 : size * LINE}>
                      {l}
                    </tspan>
                  ))}
                </text>
              );
            })
          : []),
      ];
      const base = cats.map(() => 0);
      series.forEach((s, si) =>
        s.values.forEach((v, i) => {
          const val = num(v);
          const from = stacked ? base[i] : 0;
          if (stacked) base[i] += val;
          const a = scale(from);
          const b = scale(from + val);
          const y = box.y + band * slot(i) + band * 0.16 + (stacked ? 0 : si * barH);
          body2.push(
            <rect key={`b${si}-${i}`} x={box.x + Math.min(a, b)} y={y} width={Math.abs(b - a)} height={barH} fill={colour(s, si)}>
              <title>{`${cats[i] ?? ""}${s.name ? ` · ${s.name}` : ""}: ${labelText(val)}`}</title>
            </rect>,
          );
          if (dress.data_labels && !stacked)
            body2.push(
              <text key={`l${si}-${i}`} x={box.x + Math.max(a, b) + 4} y={y + barH / 2 + 3.5} fontSize={10.5} fill={INK}>
                {labelText(val)}
              </text>,
            );
        }),
      );
    } else {
      const valueW = axes.value ? widest(tickText, 10) + 10 : 4;
      const right = width - legendW - pad;
      // category names, whole: side by side when each fits its band (wrapped in up to two
      // lines when every word does); else turned 45 degrees (every k-th when crowded), in two
      // lines and smaller type before they would take more than 45% of the chart's height
      let left = pad + valueW;
      let band = Math.max(1, right - left) / Math.max(1, cats.length);
      const one = axes.category && widest(cats) <= band - 4;
      const flat = axes.category && !one && cats.every((c) => c.split(/\s+/).every((w) => textWidth(w) <= band - 4) && wrapWhole(c, band - 4).length <= 2);
      const turn = axes.category && !one && !flat;
      const every = turn ? Math.max(1, Math.ceil(14 / band)) : 1;
      const sin = Math.SQRT1_2;
      const longest = (height * 0.45) / sin;
      const labels = cats.map((c, i) =>
        !axes.category || i % every ? null : turn ? fitWhole(c, Math.min(longest, textWidth(c) + 1), 2, LABEL, 7) : { lines: flat ? wrapWhole(c, band - 4) : [c], size: LABEL },
      );
      const reach = (l: { lines: string[]; size: number }) => Math.max(...l.lines.map((x) => textWidth(x, l.size))) * sin + l.lines.length * l.size * LINE * sin;
      if (turn) {
        // a turned name runs down to the left of its tick: room on the left for the first ones
        for (let k = 0; k < 3; k++) {
          const need = Math.max(0, ...labels.map((l, i) => (l ? reach(l) + 2 - (left + band * (i + 0.5)) : 0)));
          if (need <= 0.5) break;
          left += need;
          band = Math.max(1, right - left) / Math.max(1, cats.length);
        }
      }
      const box0 = { x: left, w: Math.max(20, right - left) };
      const axisH = !axes.category ? 4 : turn ? Math.max(...labels.map((l) => (l ? reach(l) : 0))) + 10 : Math.max(...labels.map((l) => l?.lines.length ?? 1)) * LABEL * LINE + 8;
      const box = { ...box0, y: top + (dress.data_labels ? 12 : 0), h: Math.max(20, height - top - (dress.data_labels ? 12 : 0) - axisH - bottomLegend - 6) };
      const scale = (v: number) => ((v - min) / span) * box.h;
      const zero = scale(Math.max(min, Math.min(max, 0)));
      body2 = ticks.map((t, i) => (
        <g key={`t${i}`}>
          <line x1={box.x} x2={box.x + box.w} y1={box.y + box.h - scale(t)} y2={box.y + box.h - scale(t)} stroke={t === 0 ? "#BFBFBF" : RULE} />
          {axes.value && (
            <text x={box.x - 6} y={box.y + box.h - scale(t) + 3.5} fontSize={10} textAnchor="end" fill={MUTED}>
              {tickText[i]}
            </text>
          )}
        </g>
      ));
      if (axes.category)
        cats.forEach((c, i) => {
          const l = labels[i];
          if (!l) return;
          const x = box.x + band * (i + 0.5);
          const y = box.y + box.h + 14;
          body2.push(
            turn ? (
              <text key={`c${i}`} x={x} y={y - 6} fontSize={l.size} textAnchor="end" fill={MUTED} transform={`rotate(-45 ${x} ${y - 6})`}>
                <title>{c}</title>
                {l.lines.map((t, k) => (
                  <tspan key={k} x={x} dy={k === 0 ? 0 : l.size * LINE}>
                    {t}
                  </tspan>
                ))}
              </text>
            ) : (
              <text key={`c${i}`} x={x} y={y} fontSize={LABEL} textAnchor="middle" fill={MUTED}>
                <title>{c}</title>
                {l.lines.map((t, k) => (
                  <tspan key={k} x={x} dy={k === 0 ? 0 : LABEL * LINE}>
                    {t}
                  </tspan>
                ))}
              </text>
            ),
          );
        });
      if (kind === "line" || kind === "area" || kind === "scatter" || kind === "radar") {
        series.forEach((s, si) => {
          const pts = s.values.map((v, i) => [box.x + band * (i + 0.5), box.y + box.h - scale(num(v))] as const);
          if (kind === "area") {
            const path = `${pts.map(([x, y]) => `${x},${y}`).join(" ")} ${box.x + band * (s.values.length - 0.5)},${box.y + box.h - zero} ${box.x + band * 0.5},${box.y + box.h - zero}`;
            body2.push(<polygon key={`a${si}`} points={path} fill={colour(s, si)} fillOpacity={0.55} />);
          } else if (kind !== "scatter") {
            body2.push(<polyline key={`p${si}`} points={pts.map(([x, y]) => `${x},${y}`).join(" ")} fill="none" stroke={colour(s, si)} strokeWidth={2.25} strokeLinejoin="round" />);
          }
          pts.forEach(([x, y], i) => {
            body2.push(
              <circle key={`d${si}-${i}`} cx={x} cy={y} r={kind === "scatter" ? 3.5 : pts.length > 40 ? 0 : 2.5} fill={colour(s, si)}>
                <title>{`${cats[i] ?? ""}${s.name ? ` · ${s.name}` : ""}: ${labelText(num(s.values[i]))}`}</title>
              </circle>,
            );
            if (dress.data_labels)
              body2.push(
                <text key={`l${si}-${i}`} x={x} y={y - 7} fontSize={10} textAnchor="middle" fill={INK}>
                  {labelText(num(s.values[i]))}
                </text>,
              );
          });
        });
      } else {
        const per = stacked ? 1 : Math.max(1, series.length);
        const barW = Math.max(1, (band * 0.68) / per);
        const base = cats.map(() => 0);
        series.forEach((s, si) =>
          s.values.forEach((v, i) => {
            const val = num(v);
            const from = stacked ? base[i] : 0;
            if (stacked) base[i] += val;
            const a = scale(from);
            const b = scale(from + val);
            const x = box.x + band * i + band * 0.16 + (stacked ? 0 : si * barW);
            body2.push(
              <rect key={`b${si}-${i}`} x={x} y={box.y + box.h - Math.max(a, b)} width={barW} height={Math.abs(b - a)} fill={colour(s, si)}>
                <title>{`${cats[i] ?? ""}${s.name ? ` · ${s.name}` : ""}: ${labelText(val)}`}</title>
              </rect>,
            );
            if (dress.data_labels && !stacked)
              body2.push(
                <text key={`l${si}-${i}`} x={x + barW / 2} y={box.y + box.h - Math.max(a, b) - 4} fontSize={10} textAnchor="middle" fill={INK}>
                  {labelText(val)}
                </text>,
              );
          }),
        );
      }
    }
    body = <>{body2}</>;
  }

  // the legend: at the right in a column, or under the chart in as many rows as it needs
  const legend = !showLegend ? null : legendRight ? (
    <g>
      {(() => {
        let y = titleH + 8;
        return legendCol.map((l, i) => {
          const at = y;
          y += l.lines.length * l.size * LINE + 5;
          return (
            <g key={i} transform={`translate(${width - legendW + 6},${at})`}>
              <rect y={-8} width={9} height={9} rx={1} fill={l.fill} />
              <text x={14} fontSize={l.size} fill={MUTED}>
                <title>{l.name}</title>
                {l.lines.map((t, k) => (
                  <tspan key={k} x={14} dy={k === 0 ? 0 : l.size * LINE}>
                    {t}
                  </tspan>
                ))}
              </text>
            </g>
          );
        });
      })()}
    </g>
  ) : (
    <g>
      {(() => {
        let y = height - legendH + 4 + LEG;
        return legendRows.flatMap((row, r) => {
          const total = row.reduce((a, l) => a + l.w, 0);
          let x = Math.max(pad, (width - total) / 2);
          const at = y;
          y += rowH(row);
          return row.map((l, i) => {
            const ax = x;
            x += l.w;
            return (
              <g key={`${r}-${i}`} transform={`translate(${ax},${at})`}>
                <rect y={-8} width={9} height={9} rx={1} fill={l.fill} />
                <text x={14} fontSize={LEG} fill={MUTED}>
                  <title>{l.name}</title>
                  {l.lines.map((t, k) => (
                    <tspan key={k} x={14} dy={k === 0 ? 0 : LEG * LINE}>
                      {t}
                    </tspan>
                  ))}
                </text>
              </g>
            );
          });
        });
      })()}
    </g>
  );

  return (
    <svg
      width={width}
      height={height}
      viewBox={`0 0 ${width} ${height}`}
      role="img"
      aria-label={title || "Chart"}
      data-testid="sheet-chart"
      fontFamily={FONT}
      style={{ background: "#fff", border: "1px solid #E3E3E3", borderRadius: 2 }}
    >
      {titleFit && (
        <text x={width / 2} y={8 + titleFit.size} fontSize={titleFit.size} fontWeight={600} textAnchor="middle" fill={INK}>
          <title>{title}</title>
          {titleFit.lines.map((t, k) => (
            <tspan key={k} x={width / 2} dy={k === 0 ? 0 : titleFit.size * LINE}>
              {t}
            </tspan>
          ))}
        </text>
      )}
      {body}
      {legend}
    </svg>
  );
}
