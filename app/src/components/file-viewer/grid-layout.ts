// How a workbook sheet (``/api/files/grid``) is laid out on screen: column widths and row
// heights in px, which cells a merge covers, where frozen panes stick, and each cell's CSS
// from its Excel style. Pure functions, so the grid component only draws.
import type { CSSProperties } from "react";
import type { GridAnchor, GridSheet, GridStyle } from "@/lib/api";

export type Cell = { text: string; style: number; kind: string; formula?: string };

export interface SheetLayout {
  rows: number;
  cols: number;
  widths: number[];
  heights: number[];
  /** Left edge of each column and top edge of each row, from the sheet's origin. */
  lefts: number[];
  tops: number[];
  cells: Map<number, Map<number, Cell>>;
  /** A merge's top-left cell: its spans. */
  spans: Map<string, { rowSpan: number; colSpan: number }>;
  /** Cells a merge covers (drawn by its top-left cell). */
  covered: Set<string>;
}

const key = (r: number, c: number) => `${r}:${c}`;

/** Excel's column name of a 0-based index: 0 A, 25 Z, 26 AA. */
export function columnName(index: number): string {
  let n = index + 1;
  let out = "";
  while (n > 0) {
    const m = (n - 1) % 26;
    out = String.fromCharCode(65 + m) + out;
    n = Math.floor((n - 1) / 26);
  }
  return out;
}

export function layout(sheet: GridSheet, zoom = 1): SheetLayout {
  // the used range, with a margin of blank cells as Excel shows past the last one
  const rows = Math.max(sheet.max_row, sheet.freeze.rows) + 1;
  const cols = Math.max(sheet.max_col, sheet.freeze.cols) + 1;
  const widths = Array.from({ length: cols }, () => sheet.default_col_px);
  for (const c of sheet.cols) {
    for (let i = c.from; i <= Math.min(c.to, cols - 1); i++) {
      widths[i] = c.hidden ? 0 : (c.px ?? sheet.default_col_px);
    }
  }
  const heights = Array.from({ length: rows }, () => sheet.default_row_px);
  for (const r of sheet.rows) {
    if (r.i < rows) heights[r.i] = r.hidden ? 0 : (r.px ?? sheet.default_row_px);
  }
  const z = (n: number) => Math.round(n * zoom);
  const zw = widths.map(z);
  const zh = heights.map(z);
  const lefts = [0];
  for (const w of zw) lefts.push(lefts[lefts.length - 1] + w);
  const tops = [0];
  for (const h of zh) tops.push(tops[tops.length - 1] + h);
  const cells = new Map<number, Map<number, Cell>>();
  for (const [r, c, text, style, kind, formula] of sheet.cells) {
    let row = cells.get(r);
    if (!row) cells.set(r, (row = new Map()));
    row.set(c, { text, style, kind, formula });
  }
  const spans = new Map<string, { rowSpan: number; colSpan: number }>();
  const covered = new Set<string>();
  for (const [r1, c1, r2, c2] of sheet.merges) {
    spans.set(key(r1, c1), { rowSpan: r2 - r1 + 1, colSpan: c2 - c1 + 1 });
    for (let r = r1; r <= r2; r++) for (let c = c1; c <= c2; c++) if (r !== r1 || c !== c1) covered.add(key(r, c));
  }
  return { rows, cols, widths: zw, heights: zh, lefts, tops, cells, spans, covered };
}

export function spanOf(l: SheetLayout, r: number, c: number) {
  return l.spans.get(key(r, c));
}

export function isCovered(l: SheetLayout, r: number, c: number) {
  return l.covered.has(key(r, c));
}

const FONT_FALLBACK = "Calibri, Carlito, 'Segoe UI', Arial, sans-serif";

function align(style: GridStyle, kind: string): CSSProperties["textAlign"] {
  switch (style.ha) {
    case "center":
    case "centerContinuous":
      return "center";
    case "right":
      return "right";
    case "justify":
    case "distributed":
      return "justify";
    case "left":
    case "fill":
      return "left";
    default:
      // General: numbers and dates right, true/false and errors centred, text left
      return kind === "n" || kind === "d" ? "right" : kind === "b" || kind === "e" ? "center" : "left";
  }
}

/** A cell's CSS from its Excel style, at the zoom (font sizes in pt become px). */
export function cellStyle(style: GridStyle, kind: string, font: { name?: string; size?: number }, zoom: number): CSSProperties {
  const pt = style.sz ?? font.size ?? 11;
  const deco = [style.u ? "underline" : "", style.s ? "line-through" : ""].filter(Boolean).join(" ");
  return {
    fontFamily: style.f ? `'${style.f}', ${FONT_FALLBACK}` : font.name ? `'${font.name}', ${FONT_FALLBACK}` : FONT_FALLBACK,
    fontSize: `${(pt * 4 * zoom) / 3}px`,
    fontWeight: style.b ? 700 : 400,
    fontStyle: style.i ? "italic" : undefined,
    textDecoration: deco || undefined,
    textDecorationStyle: style.u === "double" ? "double" : undefined,
    color: style.c ? `#${style.c}` : "#000000",
    backgroundColor: style.bg ? `#${style.bg}` : undefined,
    textAlign: align(style, kind),
    verticalAlign: style.va === "top" ? "top" : style.va === "center" ? "middle" : "bottom",
    whiteSpace: style.wrap ? "pre-wrap" : "pre",
    paddingLeft: style.ind ? `${style.ind * 9 * zoom + 2}px` : undefined,
    borderTop: style.bt,
    borderBottom: style.bb,
    borderLeft: style.bl,
    borderRight: style.br,
  };
}

/** Where a chart or picture sits, in px from the sheet's origin. */
export function placed(l: SheetLayout, at: GridAnchor, zoom: number) {
  const left = (l.lefts[Math.min(at.col, l.cols)] ?? 0) + at.col_off * zoom;
  const top = (l.tops[Math.min(at.row, l.rows)] ?? 0) + at.row_off * zoom;
  const right =
    at.to_col !== undefined ? (l.lefts[Math.min(at.to_col, l.cols)] ?? 0) + (at.to_col_off ?? 0) * zoom : left + (at.width ?? 0) * zoom;
  const bottom =
    at.to_row !== undefined ? (l.tops[Math.min(at.to_row, l.rows)] ?? 0) + (at.to_row_off ?? 0) * zoom : top + (at.height ?? 0) * zoom;
  return { left, top, width: Math.max(0, right - left), height: Math.max(0, bottom - top) };
}

/** How far a cell's unwrapped text may run right over the empty cells beside it (px). */
export function overflowWidth(l: SheetLayout, r: number, c: number): number {
  const row = l.cells.get(r);
  let w = l.widths[c];
  for (let k = c + 1; k < l.cols; k++) {
    if ((row?.get(k)?.text ?? "") !== "" || isCovered(l, r, k) || l.spans.has(`${r}:${k}`)) break;
    w += l.widths[k];
  }
  return w;
}
