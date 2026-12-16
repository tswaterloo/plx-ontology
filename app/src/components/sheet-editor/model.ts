/**
 * The editable grid's data, both ways, with no grid library in it (so it is tested alone):
 *
 * - `toWorkbook`: a workbook opened for editing (`/api/files/sheet`) as the grid's own
 *   workbook data: every cell with its value, formula and the workbook's own cell format
 *   (each of the file's formats is one grid style, `x<index>`, so a cell sorted, copied or
 *   moved carries the file's format with it), each sheet's widths, heights, merged cells,
 *   frozen panes, gridlines and tab colour.
 * - `collect`: the grid's state back as the save the server applies to the same file
 *   (`operating.xlsx_edit.save`): each changed sheet's cells, layout and filter, each
 *   unchanged sheet by its id and name only, and the rows and columns inserted and deleted
 *   in the order they were (undo included), so what points at moved cells moves with them.
 */

import type { ChartDress } from "@/components/file-viewer/sheet-chart";
import { officeFontFamily } from "@/lib/office-fonts";

export type SheetCellKind = "n" | "s" | "b" | "e" | "";
/** The file's cell format index; one of them with a number format the grid gave the cell; or
 * one of them (with that number format, or null) made to look as a person formatted the cell
 * (`SheetStyle`, the file's own words; the save adds it as a cell format). */
export type SheetXf = number | [number, string] | [number, string | null, SheetStyle];
/** [row, col, kind, value, formula without "=", the file's cell format] */
export type SheetCell = [number, number, SheetCellKind, number | string | boolean | null, string | null, SheetXf];

export interface SheetStyle {
  b?: boolean;
  i?: boolean;
  u?: "single" | "double";
  s?: boolean;
  sz?: number;
  c?: string;
  f?: string;
  bg?: string;
  ha?: string;
  va?: string;
  wrap?: boolean;
  ind?: number;
  rot?: number;
  bt?: string;
  bb?: string;
  bl?: string;
  br?: string;
}

export interface SheetChartSeries {
  name: string;
  categories: string[];
  values: string[];
  kind: string;
  stacked: boolean;
  color?: string;
  refs?: { name: string; categories: string; values: string };
}

export interface SheetAnchor {
  row: number;
  row_off: number;
  col: number;
  col_off: number;
  to_row?: number;
  to_row_off?: number;
  to_col?: number;
  to_col_off?: number;
  width?: number;
  height?: number;
}

export interface EditableSheet {
  id: string;
  name: string;
  hidden: boolean;
  editable: boolean;
  cells: SheetCell[];
  cols: { from: number; to: number; px?: number; hidden?: boolean }[];
  rows: { i: number; px?: number; hidden?: boolean }[];
  merges: [number, number, number, number][];
  freeze: { rows: number; cols: number };
  // each chart as the file draws it: its axes, number format, labels and legend (`ChartDress`)
  charts: ({ title: string; kind: string; series: SheetChartSeries[]; at: SheetAnchor } & ChartDress)[];
  notes: string[];
  gridlines: boolean;
  tab_color?: string | null;
  default_col_px: number;
  default_row_px: number;
  max_row: number;
  max_col: number;
  filter: string | null;
  /** The filter's criteria, each column counted from the filter's first (Excel's colId). */
  filter_columns?: FilterColumn[];
}

export interface FilterColumn {
  colId: number;
  filters?: { blank?: boolean; filters?: string[] };
  customFilters?: { and?: number; customFilters: { operator?: string; val: string | number }[] };
  /** A criterion the grid does not apply (colours, top 10): kept in the file, not shown. */
  unread?: string;
}

/** A sheet's filter as saved: its range, or its range with criteria and the rows they hide. */
export type SheetFilter = string | { ref: string; columns: FilterColumn[]; hidden: number[] };

export interface EditableWorkbook {
  handle: string;
  head: string;
  name: string;
  kind: string;
  editable: boolean;
  download_url: string | null;
  font: { name?: string; size?: number };
  styles: SheetStyle[];
  formats: string[];
  active: number;
  versions: SheetVersion[];
  sheets: EditableSheet[];
}

export interface SheetVersion {
  handle: string;
  at: string | null;
  saved: boolean;
  download_url?: string;
  restored?: string;
}

// ---------------------------------------------------------------- the grid's data (a subset)

export interface GridCellData {
  /** The file's own cell format of the cell, carried with it (the grid moves it with the cell). */
  custom?: { xf?: number } | null;
  v?: number | string | boolean | null;
  t?: number | null;
  f?: string | null;
  s?: string | Record<string, unknown> | null;
  si?: string | null;
  p?: unknown;
}

export interface GridSheetData {
  id: string;
  name: string;
  hidden?: number;
  tabColor?: string;
  rowCount?: number;
  columnCount?: number;
  freeze?: { xSplit: number; ySplit: number; startRow: number; startColumn: number };
  defaultColumnWidth?: number;
  defaultRowHeight?: number;
  mergeData?: { startRow: number; startColumn: number; endRow: number; endColumn: number }[];
  cellData?: Record<string, Record<string, GridCellData>>;
  rowData?: Record<string, { h?: number; ia?: number; hd?: number }>;
  columnData?: Record<string, { w?: number; hd?: number }>;
  showGridlines?: number;
}

export interface GridWorkbookData {
  id: string;
  name: string;
  appVersion: string;
  locale: string;
  styles: Record<string, Record<string, unknown> | null>;
  sheetOrder: string[];
  sheets: Record<string, GridSheetData>;
  resources?: { name: string; data: string }[];
}

/** The grid's own names for what a workbook carries beside its cells. */
export const FILTER_RESOURCE = "SHEET_FILTER_PLUGIN";
export const DRAWING_RESOURCE = "SHEET_DRAWING_PLUGIN";
export const CHART_COMPONENT = "PlxSheetChart";
const DRAWING_DOM = 8;

// the grid's own enum values (@univerjs/core), kept here so this file needs no grid
const CELL = { STRING: 1, NUMBER: 2, BOOLEAN: 3, FORCE_STRING: 4 } as const;
const BORDER: Record<string, number> = {
  "1px solid": 1, "1px dotted": 3, "1px dashed": 4, "2px solid": 8, "2px dashed": 9,
  "3px solid": 13, "3px double": 7,
};
const H_ALIGN: Record<string, number> = { left: 1, center: 2, centerContinuous: 2, right: 3, justify: 4, distributed: 6, fill: 1 };
const V_ALIGN: Record<string, number> = { top: 1, center: 2, bottom: 3, justify: 2, distributed: 2 };
export const ERRORS = new Set(["#NULL!", "#DIV/0!", "#VALUE!", "#REF!", "#NAME?", "#NUM!", "#N/A", "#GETTING_DATA", "#SPILL!", "#CALC!"]);
const NUMERIC = /^\s*[-+]?(\d+\.?\d*|\.\d+)([eE][-+]?\d+)?\s*$/;

export const styleId = (xf: number) => `x${xf}`;

function border(css: string | undefined) {
  if (!css) return undefined;
  const m = /^(\d+px) (\w+) #([0-9A-Fa-f]{6})$/.exec(css);
  if (!m) return undefined;
  return { s: BORDER[`${m[1]} ${m[2]}`] ?? 1, cl: { rgb: `#${m[3].toUpperCase()}` } };
}

/** One of the file's cell formats as the grid draws it. */
export function gridStyle(style: SheetStyle, format: string | undefined, font: EditableWorkbook["font"]): Record<string, unknown> {
  const out: Record<string, unknown> = {
    // the file's font, then its open twin, then a sans-serif (`office-fonts`)
    ff: officeFontFamily(style.f ?? font.name),
    fs: style.sz ?? font.size ?? 11,
  };
  if (style.b) out.bl = 1;
  if (style.i) out.it = 1;
  if (style.u) out.ul = { s: 1 };
  if (style.s) out.st = { s: 1 };
  if (style.c) out.cl = { rgb: `#${style.c}` };
  if (style.bg) out.bg = { rgb: `#${style.bg}` };
  const bd: Record<string, unknown> = {};
  for (const [key, side] of [["bt", "t"], ["bb", "b"], ["bl", "l"], ["br", "r"]] as const) {
    const b = border(style[key]);
    if (b) bd[side] = b;
  }
  if (Object.keys(bd).length) out.bd = bd;
  if (style.ha && H_ALIGN[style.ha]) out.ht = H_ALIGN[style.ha];
  if (style.va && V_ALIGN[style.va]) out.vt = V_ALIGN[style.va];
  if (style.wrap) out.tb = 3;
  if (style.rot) out.tr = { a: style.rot > 90 ? 90 - style.rot : style.rot };
  if (format && format !== "General") out.n = { pattern: format };
  return out;
}

function cellData(cell: SheetCell): GridCellData {
  const [, , kind, value, formula, xf] = cell;
  const own = typeof xf === "number" ? xf : xf[0];
  const out: GridCellData = { s: styleId(own), custom: { xf: own } };
  if (formula) out.f = `=${formula}`;
  if (kind === "n") {
    out.v = value as number;
    out.t = CELL.NUMBER;
  } else if (kind === "b") {
    out.v = value ? 1 : 0;
    out.t = CELL.BOOLEAN;
  } else if (kind === "s" || kind === "e") {
    out.v = String(value ?? "");
    out.t = kind === "s" && NUMERIC.test(String(value)) ? CELL.FORCE_STRING : CELL.STRING;
  }
  return out;
}

function widthOf(sheet: EditableSheet, c: number): number {
  const col = sheet.cols.find((x) => x.from <= c && c <= x.to);
  return col?.hidden ? 0 : (col?.px ?? sheet.default_col_px ?? 64);
}

/** A row's height as Excel draws it: its own, else tall enough for its largest font (Excel
 * grows a row of default height to fit; the grid does not on opening). */
function heightOf(sheet: EditableSheet, r: number, tallest: Map<number, number>): number {
  const row = sheet.rows.find((x) => x.i === r);
  if (row?.hidden) return 0;
  if (row?.px != null) return row.px;
  const pt = tallest.get(r);
  const fit = pt ? Math.ceil((pt * 1.36 * 4) / 3) : 0;
  return Math.max(sheet.default_row_px || 20, fit);
}

function fontRows(sheet: EditableSheet, book: EditableWorkbook): Map<number, number> {
  const base = book.font.size ?? 11;
  const out = new Map<number, number>();
  for (const [r, , kind, , , xf] of sheet.cells) {
    if (!kind) continue;
    const pt = book.styles[typeof xf === "number" ? xf : xf[0]]?.sz ?? base;
    if (pt > base && pt > (out.get(r) ?? 0)) out.set(r, pt);
  }
  return out;
}

/** The fonts the workbook draws its cells in (each family with the bold and italic it is
 * used in) and the characters drawn, so the grid loads them before it draws
 * (`office-fonts.loadOfficeFonts`). */
export function bookFonts(book: EditableWorkbook): { fonts: { family: string | null; bold: boolean; italic: boolean }[]; text: string } {
  const seen = new Map<string, { family: string | null; bold: boolean; italic: boolean }>();
  const add = (family: string | null | undefined, bold = false, italic = false) => {
    const f = { family: family ?? null, bold, italic };
    seen.set(JSON.stringify(f), f);
  };
  add(book.font.name);
  const chars = new Set("0123456789.,-()%$#");
  for (const sheet of book.sheets) {
    for (const [, , kind, value, , xf] of sheet.cells) {
      if (!kind) continue;
      const st = book.styles[typeof xf === "number" ? xf : xf[0]];
      add(st?.f ?? book.font.name, Boolean(st?.b), Boolean(st?.i));
      if (typeof value === "string") for (const ch of value) chars.add(ch);
    }
  }
  return { fonts: [...seen.values()], text: [...chars].join("") };
}

/** Where a chart sits, cell by cell, and its size: the file's own anchor (a one-cell anchor's
 * far corner found from its size). */
export function chartPlace(sheet: EditableSheet, at: SheetAnchor, tallest: Map<number, number> = new Map()) {
  const w0 = (c: number) => widthOf(sheet, c);
  const h0 = (r: number) => heightOf(sheet, r, tallest);
  let width = at.width ?? 0;
  let height = at.height ?? 0;
  let to = { column: at.col, columnOffset: at.col_off, row: at.row, rowOffset: at.row_off };
  if (at.to_col != null && at.to_row != null) {
    to = { column: at.to_col, columnOffset: at.to_col_off ?? 0, row: at.to_row, rowOffset: at.to_row_off ?? 0 };
    width = to.columnOffset - at.col_off;
    for (let c = at.col; c < at.to_col; c++) width += w0(c);
    height = to.rowOffset - at.row_off;
    for (let r = at.row; r < at.to_row; r++) height += h0(r);
  } else {
    let left = width + at.col_off;
    let c = at.col;
    while (left > w0(c) && c < at.col + 500) left -= w0(c++);
    let top = height + at.row_off;
    let r = at.row;
    while (top > h0(r) && r < at.row + 2000) top -= h0(r++);
    to = { column: c, columnOffset: left, row: r, rowOffset: top };
  }
  return {
    from: { column: at.col, columnOffset: at.col_off, row: at.row, rowOffset: at.row_off },
    to,
    width: Math.max(160, width),
    height: Math.max(120, height),
  };
}

/** The workbook as the grid's own data (module doc): `host` names the grid its charts are
 * drawn in (each chart a floating element the grid places by its cells). */
export function toWorkbook(book: EditableWorkbook, unitId: string, host = unitId): GridWorkbookData {
  const styles: GridWorkbookData["styles"] = {};
  book.styles.forEach((s, i) => {
    styles[styleId(i)] = gridStyle(s, book.formats[i], book.font);
  });
  const sheets: GridWorkbookData["sheets"] = {};
  for (const sheet of book.sheets) {
    const cells: Record<string, Record<string, GridCellData>> = {};
    for (const c of sheet.cells) (cells[c[0]] ??= {})[c[1]] = cellData(c);
    const rowData: GridSheetData["rowData"] = {};
    const tallest = fontRows(sheet, book);
    // rows the file's filter hides are the filter's to show again, not hidden rows
    const filtered = sheet.filter && (sheet.filter_columns ?? []).some((c) => !c.unread) ? parseRef(`x!${sheet.filter}`) : null;
    for (const r of sheet.rows) {
      const byFilter = filtered && r.i > filtered.r1 && r.i <= filtered.r2;
      rowData[r.i] = { ...(r.px != null ? { h: r.px, ia: 0 } : {}), ...(r.hidden && !byFilter ? { hd: 1 } : {}) };
    }
    for (const r of tallest.keys()) {
      if (rowData[r]?.h == null) rowData[r] = { ...rowData[r], h: heightOf(sheet, r, tallest) };
    }
    const columnData: GridSheetData["columnData"] = {};
    for (const c of sheet.cols) {
      for (let i = c.from; i <= Math.min(c.to, c.from + 16_383); i++) {
        columnData[i] = { ...(c.px != null ? { w: c.px } : {}), ...(c.hidden ? { hd: 1 } : {}) };
      }
    }
    const { rows: fr, cols: fc } = sheet.freeze;
    sheets[sheet.id] = {
      id: sheet.id,
      name: sheet.name,
      hidden: sheet.hidden ? 1 : 0,
      ...(sheet.tab_color ? { tabColor: `#${sheet.tab_color}` } : {}),
      rowCount: Math.max(sheet.max_row + 200, 1000),
      columnCount: Math.max(sheet.max_col + 10, 26),
      freeze: { xSplit: fc, ySplit: fr, startRow: fr > 0 ? fr : -1, startColumn: fc > 0 ? fc : -1 },
      defaultColumnWidth: sheet.default_col_px || 64,
      defaultRowHeight: sheet.default_row_px || 20,
      mergeData: sheet.merges.map(([startRow, startColumn, endRow, endColumn]) => ({ startRow, startColumn, endRow, endColumn })),
      cellData: cells,
      rowData,
      columnData,
      showGridlines: sheet.gridlines ? 1 : 0,
    };
  }
  const filters: Record<string, unknown> = {};
  const drawings: Record<string, { data: Record<string, unknown>; order: string[] }> = {};
  for (const sheet of book.sheets) {
    const f = sheet.filter ? parseRef(`x!${sheet.filter}`) : null;
    if (f) {
      // the grid counts a filter's columns across the sheet, Excel from the filter's first
      const filterColumns = (sheet.filter_columns ?? []).filter((c) => !c.unread).map(({ unread: _u, ...c }) => ({ ...c, colId: f.c1 + c.colId }));
      filters[sheet.id] = { ref: { startRow: f.r1, startColumn: f.c1, endRow: f.r2, endColumn: f.c2 }, ...(filterColumns.length ? { filterColumns } : {}) };
    }
    const tallest = fontRows(sheet, book);
    sheet.charts.forEach((chart, i) => {
      const place = chartPlace(sheet, chart.at, tallest);
      const drawingId = `chart-${sheet.id}-${i}`;
      const at = { from: place.from, to: place.to };
      const sheetDrawings = (drawings[sheet.id] ??= { data: {}, order: [] });
      sheetDrawings.data[drawingId] = {
        unitId,
        subUnitId: sheet.id,
        drawingId,
        drawingType: DRAWING_DOM,
        componentKey: CHART_COMPONENT,
        sheetTransform: at,
        axisAlignSheetTransform: at,
        transform: { left: 0, top: 0, width: place.width, height: place.height },
        data: { host, key: `${sheet.id}:${i}`, width: place.width, height: place.height },
        allowTransform: false,
      };
      sheetDrawings.order.push(drawingId);
    });
  }
  return {
    id: unitId,
    name: book.name,
    appVersion: "1.6.3",
    locale: "enUS",
    styles,
    sheetOrder: book.sheets.map((s) => s.id),
    sheets,
    resources: [
      { name: FILTER_RESOURCE, data: JSON.stringify(filters) },
      { name: DRAWING_RESOURCE, data: JSON.stringify(drawings) },
    ],
  };
}

// ---------------------------------------------------------------- back to the file

export type SheetOp = { op: "insert_rows" | "delete_rows" | "insert_cols" | "delete_cols"; sheet: string; at: number; n: number };

export interface SheetEditPayload {
  sheets: Record<string, unknown>[];
  /** The file's sheets deleted in the grid: a sheet the save does not name is refused. */
  deleted: string[];
  ops: SheetOp[];
  active?: number;
}

export interface Collected {
  payload: SheetEditPayload;
  /** Cells with formatting a cell format of the file cannot hold (said in `notes`). */
  restyled: number;
  /** Sheet id -> its state, to tell a changed sheet from an unchanged one. */
  states: Record<string, string>;
  /** Sheet id -> its state as a person changes it: a formula cell by its formula and format,
   * not the value the grid calculates for it (`changedByPerson`). */
  edits: Record<string, string>;
  /** What the save does not carry, in the person's words. */
  notes: string[];
}

function same(a: Record<string, unknown>, b: Record<string, unknown>): boolean {
  const keys = new Set([...Object.keys(a), ...Object.keys(b)]);
  for (const k of keys) {
    const x = a[k];
    const y = b[k];
    if (x && y && typeof x === "object" && typeof y === "object") {
      if (!same(x as Record<string, unknown>, y as Record<string, unknown>)) return false;
    } else if (x !== y) return false;
  }
  return true;
}

const H_NAME: Record<number, string> = { 1: "left", 2: "center", 3: "right", 4: "justify", 6: "distributed" };
const V_NAME: Record<number, string> = { 1: "top", 2: "center", 3: "bottom" };
const BORDER_CSS: Record<number, string> = {
  1: "1px solid", 2: "1px solid", 3: "1px dotted", 4: "1px dashed", 5: "1px dashed", 6: "1px dashed",
  7: "3px double", 8: "2px solid", 9: "2px dashed", 10: "2px dashed", 11: "2px dashed", 12: "2px dashed", 13: "3px solid",
};
/** What the grid can set on a cell that the file's cell formats do not hold, in a person's words. */
const UNWRITTEN: Record<string, string> = {
  va: "superscript and subscript", ol: "overline", pd: "cell padding", tr: "vertical text",
  bd: "diagonal borders",
};

/** A colour the grid wrote (`#RRGGBB`, `#RGB`, `rgb(r, g, b)`) as the file writes one
 * (`RRGGBB`); null when it is not one. */
export function hexOf(colour: unknown): string | null {
  if (typeof colour !== "string") return null;
  const t = colour.trim();
  let m = /^#?([0-9a-f]{6})$/i.exec(t);
  if (m) return m[1].toUpperCase();
  m = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(t);
  if (m) return (m[1] + m[1] + m[2] + m[2] + m[3] + m[3]).toUpperCase();
  m = /^rgba?\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})/i.exec(t);
  if (m) return [m[1], m[2], m[3]].map((x) => Math.min(255, Number(x)).toString(16).padStart(2, "0")).join("").toUpperCase();
  return null;
}

/** A cell's grid style in the file's own words (`SheetStyle`, as the workbook was opened):
 * font, size, bold, italic, underline, strike, colour, fill, borders, alignment, wrap and
 * rotation; `unwritten`: what the grid set that a cell format of the file cannot hold, said to
 * the person (never dropped silently). `base`: the cell's own format, for what the grid does
 * not show (its indent). */
export function lookOf(style: Record<string, unknown>, base: SheetStyle = {}): { look: SheetStyle; unwritten: string[] } {
  const look: SheetStyle = {};
  const unwritten: string[] = [];
  if (base.ind) look.ind = base.ind;
  for (const [key, value] of Object.entries(style)) {
    if (value == null || value === 0 || value === "" || key === "n") continue;
    switch (key) {
      case "ff": {
        const first = String(value).split(",")[0].trim().replace(/^["']|["']$/g, "");
        if (first) look.f = first;
        break;
      }
      case "fs":
        if (typeof value === "number") look.sz = value;
        break;
      case "bl":
        look.b = true;
        break;
      case "it":
        look.i = true;
        break;
      case "ul":
        if ((value as { s?: number }).s) look.u = base.u === "double" ? "double" : "single";
        break;
      case "st":
        if ((value as { s?: number }).s) look.s = true;
        break;
      case "cl":
      case "bg": {
        const hex = hexOf((value as { rgb?: unknown }).rgb);
        if (hex) look[key === "cl" ? "c" : "bg"] = hex;
        else if ((value as { rgb?: unknown }).rgb) unwritten.push(key === "cl" ? "a theme text colour" : "a theme fill");
        break;
      }
      case "bd":
        for (const [side, b] of Object.entries(value as Record<string, { s?: number; cl?: { rgb?: unknown } } | null>)) {
          if (!b || !b.s) continue;
          const at = ({ t: "bt", b: "bb", l: "bl", r: "br" } as const)[side as "t" | "b" | "l" | "r"];
          if (!at) {
            unwritten.push(UNWRITTEN.bd);
            continue;
          }
          look[at] = `${BORDER_CSS[b.s] ?? "1px solid"} #${hexOf(b.cl?.rgb) ?? "000000"}`;
        }
        break;
      case "ht":
        if (H_NAME[value as number]) look.ha = H_NAME[value as number];
        break;
      case "vt":
        if (V_NAME[value as number]) look.va = V_NAME[value as number];
        break;
      case "tb":
        if (value === 3) look.wrap = true;
        break;
      case "tr": {
        const tr = value as { a?: number; v?: number };
        if (tr.v) unwritten.push(UNWRITTEN.tr);
        else if (tr.a) look.rot = tr.a < 0 ? 90 - tr.a : tr.a;
        break;
      }
      default:
        unwritten.push(UNWRITTEN[key] ?? `"${key}"`);
    }
  }
  return { look, unwritten };
}

/** A cell's grid style object (its id read; the grid editor's own ink, stamped on a cell typed
 * into, read as the colour `base` had: not a colour the person chose). */
function styleObject(s: GridCellData["s"], styles: GridWorkbookData["styles"], known: Record<string, unknown>[], base: Record<string, unknown> | undefined, ink?: string): Record<string, unknown> {
  let style: Record<string, unknown> = {};
  if (typeof s === "string") {
    const m = /^x(\d+)$/.exec(s);
    style = (m && Number(m[1]) < known.length ? known[Number(m[1])] : styles[s]) ?? {};
  } else if (s && typeof s === "object") style = s;
  if (ink && (style.cl as { rgb?: string } | undefined)?.rgb?.toUpperCase() === ink.toUpperCase()) {
    const { cl: _cl, ...rest } = style;
    style = base?.cl ? { ...rest, cl: base.cl } : rest;
  }
  return style;
}

/** The file's format of a cell's grid style (`cellXf`), for a cell with no format of its own. */
export function xfOf(s: GridCellData["s"], styles: GridWorkbookData["styles"], known: Record<string, unknown>[], ink?: string, fileStyles: SheetStyle[] = []): { xf: SheetXf; unwritten: string[] } {
  const style = styleObject(s, styles, known, undefined, ink);
  if (Object.keys(style).length === 0) return { xf: 0, unwritten: [] };
  const i = known.findIndex((k) => same(k, style));
  if (i >= 0) return { xf: i, unwritten: [] };
  return restyled(0, style, known, fileStyles);
}

function restyled(base: number, style: Record<string, unknown>, known: Record<string, unknown>[], fileStyles: SheetStyle[]): { xf: SheetXf; unwritten: string[] } {
  const raw = (style.n as { pattern?: unknown } | undefined)?.pattern;
  const pattern = typeof raw === "string" && raw ? raw : null;
  const { n: _n, ...rest } = style;
  // a number format given to a cell whose look is the file's format's
  const j = [base, ...known.keys()].find((k) => {
    const { n: _kn, ...kr } = known[k] ?? {};
    return same(kr, rest);
  });
  if (j != null) {
    const own = (known[j]?.n as { pattern?: unknown } | undefined)?.pattern ?? null;
    return { xf: pattern && pattern !== own ? [j, pattern] : j, unwritten: [] };
  }
  const { look, unwritten } = lookOf(rest, fileStyles[base]);
  return { xf: [base, pattern, look], unwritten };
}

/** The file's format of a cell as the grid leaves it. A cell the file had carries its own
 * format (`custom.xf`): a value typed keeps it (the grid's editor stamps its own text colour
 * on an edited cell, which is not a change the person made); a number format the grid gave
 * it is kept with it; formatting a person gave it (bold, a colour, a border, an alignment)
 * is that format made to look so (`SheetXf`). A cell the grid made takes the file's format
 * its style equals, else the default one made to look as it does. */
export function cellXf(d: GridCellData, styles: GridWorkbookData["styles"], known: Record<string, unknown>[], _formats: string[], ink?: string, fileStyles: SheetStyle[] = []): { xf: SheetXf; unwritten: string[] } {
  const own = d.custom?.xf;
  if (typeof own === "number" && own >= 0 && own < known.length) {
    if (d.s === styleId(own)) return { xf: own, unwritten: [] };
    const style = styleObject(d.s, styles, known, known[own], ink);
    if (same(style, known[own])) return { xf: own, unwritten: [] };
    const i = known.findIndex((k) => same(k, style));
    if (i >= 0) return { xf: i, unwritten: [] };
    return restyled(own, style, known, fileStyles);
  }
  return xfOf(d.s, styles, known, ink, fileStyles);
}

function cellOut(r: number, c: number, d: GridCellData, xf: SheetXf): SheetCell | null {
  const formula = typeof d.f === "string" && d.f.startsWith("=") ? d.f.slice(1) : null;
  const v = d.v;
  let kind: SheetCellKind = "";
  let value: SheetCell[3] = null;
  if (v != null && v !== "") {
    if (d.t === CELL.BOOLEAN || typeof v === "boolean") {
      kind = "b";
      value = v === true || v === 1 || v === "1" || (typeof v === "string" && v.toUpperCase() === "TRUE");
    } else if (typeof v === "number" && Number.isFinite(v)) {
      kind = "n";
      value = v;
    } else if (d.t === CELL.NUMBER && typeof v === "string" && NUMERIC.test(v)) {
      kind = "n";
      value = Number(v);
    } else if (typeof v === "string" && ERRORS.has(v) && formula) {
      kind = "e";
      value = v;
    } else {
      kind = "s";
      value = String(v);
    }
  }
  if (!kind && !formula && !xf) return null;
  return [r, c, kind, value, formula, xf];
}

/** The grid's state as the save (module doc). `baseline`: each sheet's state as opened;
 * `ops`: what moved, in order; `filters`: each sheet's filter range now. */
export function collect(
  data: GridWorkbookData,
  book: EditableWorkbook,
  baseline: Record<string, string> | null,
  ops: SheetOp[],
  filters: Record<string, SheetFilter | null>,
  active?: number,
  /** The grid editor's own text colour (`xfOf`). */
  ink?: string,
): Collected {
  const known = book.styles.map((s, i) => gridStyle(s, book.formats[i], book.font));
  const opened = new Set(book.sheets.map((s) => s.id));
  const editable = new Set(book.sheets.filter((s) => s.editable).map((s) => s.id));
  const moved = new Set(ops.map((o) => o.sheet));
  const out: Record<string, unknown>[] = [];
  const states: Record<string, string> = {};
  const edits: Record<string, string> = {};
  let restyledCells = 0;
  const unwritten = new Set<string>();
  for (const id of data.sheetOrder) {
    const sheet = data.sheets[id];
    if (!sheet) continue;
    const isNew = !opened.has(id);
    const cells: SheetCell[] = [];
    for (const [rk, row] of Object.entries(sheet.cellData ?? {})) {
      for (const [ck, d] of Object.entries(row ?? {})) {
        if (!d) continue;
        const got = cellXf(d, data.styles, known, book.formats, ink, book.styles);
        if (got.unwritten.length) {
          restyledCells += 1;
          got.unwritten.forEach((u) => unwritten.add(u));
        }
        const cell = cellOut(Number(rk), Number(ck), d, got.xf);
        if (cell) cells.push(cell);
      }
    }
    cells.sort((a, b) => a[0] - b[0] || a[1] - b[1]);
    const widths: Record<string, number> = {};
    const hiddenCols: number[] = [];
    for (const [k, col] of Object.entries(sheet.columnData ?? {})) {
      if (col?.w != null) widths[k] = Math.round(col.w);
      if (col?.hd) hiddenCols.push(Number(k));
    }
    const heights: Record<string, [number, boolean]> = {};
    const hiddenRows: number[] = [];
    for (const [k, row] of Object.entries(sheet.rowData ?? {})) {
      if (row?.h != null && row.ia === 0) heights[k] = [Math.round(row.h), true];
      if (row?.hd) hiddenRows.push(Number(k));
    }
    const fz = sheet.freeze;
    const state = {
      cells,
      widths,
      heights,
      hidden_rows: hiddenRows.sort((a, b) => a - b),
      hidden_cols: hiddenCols.sort((a, b) => a - b),
      merges: (sheet.mergeData ?? []).map((m) => [m.startRow, m.startColumn, m.endRow, m.endColumn]),
      freeze: { rows: fz && fz.startRow > 0 ? fz.startRow : 0, cols: fz && fz.startColumn > 0 ? fz.startColumn : 0 },
      filter: filters[id] ?? null,
    };
    const key = JSON.stringify(state);
    states[id] = key;
    edits[id] = JSON.stringify({ ...state, cells: cells.map(([r, c, kind, value, formula, xf]) => (formula ? [r, c, formula, xf] : [r, c, kind, value, null, xf])) });
    const head = { id, name: sheet.name, hidden: Boolean(sheet.hidden) };
    const changed = isNew || moved.has(id) || !baseline || baseline[id] !== key;
    if (changed && (isNew || editable.has(id))) out.push({ ...head, ...(isNew ? { new: true } : {}), ...state });
    else out.push(head);
  }
  const deleted = book.sheets.map((s) => s.id).filter((id) => !data.sheetOrder.includes(id) || !data.sheets[id]);
  const notes = restyledCells
    ? [`Some formatting on ${restyledCells} ${restyledCells === 1 ? "cell" : "cells"} is not kept, as Excel's cell formats cannot hold it: ${[...unwritten].join(", ")}. The rest of the formatting is saved.`]
    : [];
  return { payload: { sheets: out, deleted, ops, ...(active != null ? { active } : {}) }, restyled: restyledCells, states, edits, notes };
}

/** Whether a person changed the workbook since `opened` (each sheet's `edits` then): a value,
 * formula or format typed, a sheet's layout, filter, name or visibility, a sheet added or
 * removed, a row or column inserted or deleted. What the grid does by itself on opening (the
 * formulas calculated again, their values a rounding apart from the file's) is not a change:
 * a formula cell counts by its formula, and its value follows the cells it reads. */
export function changedByPerson(opened: Record<string, string>, now: Record<string, string>, ops: SheetOp[]): boolean {
  if (ops.length > 0) return true;
  const ids = Object.keys(now);
  if (ids.length !== Object.keys(opened).length) return true;
  return ids.some((id) => opened[id] !== now[id]);
}

/** A grid mutation as the save's move of rows or columns (null: not one). */
export function opOf(id: string, params: unknown): SheetOp | null {
  const p = params as { subUnitId?: string; range?: { startRow: number; endRow: number; startColumn: number; endColumn: number } } | undefined;
  if (!p?.subUnitId || !p.range) return null;
  const rows = { at: p.range.startRow, n: p.range.endRow - p.range.startRow + 1 };
  const cols = { at: p.range.startColumn, n: p.range.endColumn - p.range.startColumn + 1 };
  switch (id) {
    case "sheet.mutation.insert-row":
      return { op: "insert_rows", sheet: p.subUnitId, ...rows };
    case "sheet.mutation.remove-rows":
      return { op: "delete_rows", sheet: p.subUnitId, ...rows };
    case "sheet.mutation.insert-col":
      return { op: "insert_cols", sheet: p.subUnitId, ...cols };
    case "sheet.mutation.remove-col":
      return { op: "delete_cols", sheet: p.subUnitId, ...cols };
    default:
      return null;
  }
}

/** Grid changes a save cannot carry, refused before they happen (moving whole rows or columns
 * by dragging: what points at them would not follow). */
export const REFUSED_COMMANDS = new Set([
  "sheet.command.move-rows",
  "sheet.command.move-cols",
  "sheet.mutation.move-rows",
  "sheet.mutation.move-columns",
]);

// ---------------------------------------------------------------- charts

const REF = /^\(?((?:'(?:[^']|'')+'|[^!'()]+))!\$?([A-Za-z]{1,3})\$?(\d+)(?::\$?([A-Za-z]{1,3})\$?(\d+))?\)?$/;

export function colIndex(letters: string): number {
  let n = 0;
  for (const ch of letters.toUpperCase()) n = n * 26 + ch.charCodeAt(0) - 64;
  return n - 1;
}

/** A chart's range as a sheet name and cells; null when it is not one sheet's cells. */
export function parseRef(ref: string): { sheet: string; r1: number; c1: number; r2: number; c2: number } | null {
  const m = REF.exec(ref.trim());
  if (!m) return null;
  const sheet = m[1].startsWith("'") ? m[1].slice(1, -1).replace(/''/g, "'") : m[1];
  const r1 = Number(m[3]) - 1;
  const c1 = colIndex(m[2]);
  const r2 = m[5] ? Number(m[5]) - 1 : r1;
  const c2 = m[4] ? colIndex(m[4]) : c1;
  return { sheet, r1: Math.min(r1, r2), c1: Math.min(c1, c2), r2: Math.max(r1, r2), c2: Math.max(c1, c2) };
}

/** A series drawn from the cells as they are now (`read`: a range's values, row by row: raw
 * numbers for the values, shown texts for the names and categories); the file's cached
 * points for a range that is not cells this reads. */
export function liveSeries(
  series: SheetChartSeries,
  read: (ref: NonNullable<ReturnType<typeof parseRef>>, numbers: boolean) => string[] | null,
): SheetChartSeries {
  const refs = series.refs;
  if (!refs) return series;
  const of = (text: string, fallback: string[], numbers: boolean) => {
    const r = text ? parseRef(text) : null;
    return (r && read(r, numbers)) ?? fallback;
  };
  return {
    ...series,
    name: refs.name ? (of(refs.name, [series.name], false)[0] ?? series.name) : series.name,
    values: of(refs.values, series.values, true),
    categories: of(refs.categories, series.categories, false),
  };
}
