"use client";

/**
 * The grid itself: Univer (Apache-2.0, https://github.com/dream-num/univer) mounted on one
 * element with its open presets (cells and formulas with their engine, sort, filter, floating
 * drawings for charts). Loaded only when a workbook is shown (`sheet-editor.tsx` imports this
 * file lazily). What it adds to Univer:
 *
 * - the workbook from `/api/files/sheet` as Univer's data (`model.toWorkbook`);
 * - every row and column inserted or deleted recorded in order, undo included (the save
 *   moves what points at them: `model.opOf`); moving whole rows or columns by dragging is
 *   refused before it happens, said to the person (what points at them would not follow);
 * - each chart of the file drawn where the file anchors it, redrawn from the cells it plots
 *   as they change (`model.liveSeries`), with the app's own chart drawing (`SheetChart`);
 * - `collect`: the grid's state as the save (`model.collect`).
 */

import { useEffect, useState } from "react";
import { createUniver, LocaleType, mergeLocales, defaultTheme } from "@univerjs/presets";
import { UniverSheetsCorePreset } from "@univerjs/preset-sheets-core";
import sheetsCoreEnUS from "@univerjs/preset-sheets-core/locales/en-US";
import { UniverSheetsSortPreset } from "@univerjs/preset-sheets-sort";
import sheetsSortEnUS from "@univerjs/preset-sheets-sort/locales/en-US";
import { UniverSheetsFilterPreset } from "@univerjs/preset-sheets-filter";
import sheetsFilterEnUS from "@univerjs/preset-sheets-filter/locales/en-US";
import { UniverSheetsDrawingPreset } from "@univerjs/preset-sheets-drawing";
import sheetsDrawingEnUS from "@univerjs/preset-sheets-drawing/locales/en-US";
import "@univerjs/preset-sheets-core/lib/index.css";
import "@univerjs/preset-sheets-sort/lib/index.css";
import "@univerjs/preset-sheets-filter/lib/index.css";
import "@univerjs/preset-sheets-drawing/lib/index.css";
// the grid's notices (sonner, inside Univer's design kit) insert their CSS as a <style>
// element, which the app's nonce-only style policy refuses: the same CSS, bundled
import "sonner/dist/styles.css";
import { SheetChart } from "@/components/file-viewer/sheet-chart";
import {
  CHART_COMPONENT,
  changedByPerson,
  collect,
  liveSeries,
  opOf,
  REFUSED_COMMANDS,
  toWorkbook,
  type Collected,
  type EditableWorkbook,
  type FilterColumn,
  type GridWorkbookData,
  type SheetFilter,
  type SheetOp,
} from "./model";

export interface SheetHost {
  /** The grid's state as the save; `await`s the formula engine first. */
  collect(): Promise<Collected>;
  /** The grid as it is now is what is saved: later changes are measured from here. */
  saved(got: Collected): void;
  changed(): boolean;
  undo(): void;
  redo(): void;
  /** Sort the selected cells' block by the selected column; a sentence when it can't. */
  sort(ascending: boolean): string | null;
  /** A filter over the selected block, or the sheet's filter removed. */
  filter(): string | null;
  /** The top rows frozen down to the selected row (none: unfrozen). */
  freeze(): void;
  dispose(): void;
}

type Api = ReturnType<typeof createUniver>["univerAPI"];
type Chart = EditableWorkbook["sheets"][number]["charts"][number];

// each grid's charts, read by the chart component Univer draws (it gets only `data`)
const hosts = new Map<string, { api: Api; charts: Map<string, Chart>; listeners: Set<() => void> }>();

function LiveChart({ data }: { data?: { host: string; key: string; width: number; height: number } }) {
  const entry = data ? hosts.get(data.host) : undefined;
  const [, setTick] = useState(0);
  useEffect(() => {
    if (!entry) return;
    const fn = () => setTick((t) => t + 1);
    entry.listeners.add(fn);
    return () => {
      entry.listeners.delete(fn);
    };
  }, [entry]);
  const chart = entry?.charts.get(data?.key ?? "");
  if (!entry || !chart || !data) return null;
  const wb = entry.api.getActiveWorkbook();
  const read = (r: { sheet: string; r1: number; c1: number; r2: number; c2: number }, numbers: boolean) => {
    const ws = wb?.getSheetByName(r.sheet);
    if (!ws) return null;
    const range = ws.getRange(r.r1, r.c1, r.r2 - r.r1 + 1, r.c2 - r.c1 + 1);
    const grid: unknown[][] = numbers ? range.getValues() : range.getDisplayValues();
    return grid.flat().map((v) => (v == null ? "" : String(v)));
  };
  const series = chart.series.map((s) => liveSeries(s, read));
  return (
    <div data-testid="sheet-editor-chart" className="h-full w-full overflow-hidden bg-white" style={{ border: "1px solid #D9D9D9" }}>
      <SheetChart title={chart.title} kind={chart.kind} series={series} width={data.width} height={data.height} dress={chart} />
    </div>
  );
}

/** The grid's theme as CSS variables on the page. Univer writes them in a <style> element of
 * its own, which the app's content security policy (styles by nonce only) refuses; set
 * through the page's style object, which the policy allows, they are the same variables. */
function applyTheme(theme: unknown, root: HTMLElement = document.documentElement) {
  const walk = (obj: unknown, path: string) => {
    if (!obj || typeof obj !== "object") return;
    for (const [key, value] of Object.entries(obj as Record<string, unknown>)) {
      const name = path ? `${path}-${key}` : key;
      if (value && typeof value === "object") walk(value, name);
      else if (value != null) root.style.setProperty(`--univer-${name}`, String(value));
    }
  };
  walk(theme, "");
}

const MUTATION = 2;
// the text colour the grid's cell editor writes on a cell typed into (its theme's ink)
const INK = (defaultTheme as unknown as { gray?: Record<string, string> }).gray?.["900"];
let seq = 0;

/** Univer on `el` with `book` in it (module doc). */
export function mountSheet(
  el: HTMLElement,
  book: EditableWorkbook,
  on: { change: () => void; refused: (message: string) => void; dark?: boolean },
): SheetHost {
  const { univer, univerAPI: api } = createUniver({
    locale: LocaleType.EN_US,
    locales: {
      [LocaleType.EN_US]: mergeLocales(sheetsCoreEnUS, sheetsSortEnUS, sheetsFilterEnUS, sheetsDrawingEnUS),
    },
    theme: defaultTheme,
    darkMode: Boolean(on.dark),
    presets: [
      UniverSheetsCorePreset({ container: el, header: true, toolbar: true, footer: { sheetBar: true, statisticBar: true, menus: false, zoomSlider: true }, formulaBar: true }),
      UniverSheetsSortPreset(),
      UniverSheetsFilterPreset(),
      UniverSheetsDrawingPreset(),
    ],
  });
  applyTheme(defaultTheme);
  const hostKey = `plx-sheet-${++seq}`;
  const unitId = `${hostKey}-book`;
  // the charts of the file, each drawn where the file anchors it (the workbook data places
  // them by their cells, so they move with inserted rows and columns)
  const charts = new Map<string, Chart>();
  const listeners = new Set<() => void>();
  book.sheets.forEach((s) => s.charts.forEach((chart, i) => charts.set(`${s.id}:${i}`, chart)));
  hosts.set(hostKey, { api, charts, listeners });
  const registered = api.registerComponent(CHART_COMPONENT, LiveChart as never);
  const data = toWorkbook(book, unitId, hostKey);
  const wb = api.createWorkbook(data as unknown as Parameters<Api["createWorkbook"]>[0]);
  const ops: SheetOp[] = [];
  // each sheet as opened (or last saved): `baseline` whole, to save only the sheets that
  // changed; `opened` as a person changes it, to tell whether one did (`changedByPerson`)
  let baseline: Record<string, string> | null = null;
  let opened: Record<string, string> = {};
  let dirty = false;

  // each sheet's filter: its range, and the criteria set on it with the rows they hide
  let colourFilters = 0;
  const filters = (): Record<string, SheetFilter | null> => {
    const out: Record<string, SheetFilter | null> = {};
    colourFilters = 0;
    for (const ws of wb.getSheets()) {
      const f = ws.getFilter();
      if (!f) {
        out[ws.getSheetId()] = null;
        continue;
      }
      const range = f.getRange();
      const c1 = range.getColumn();
      const columns: FilterColumn[] = [];
      for (let c = c1; c < c1 + range.getWidth(); c++) {
        const crit = f.getColumnFilterCriteria(c) as FilterColumn | null | undefined;
        if (!crit) continue;
        if (crit.filters) columns.push({ colId: c - c1, filters: crit.filters });
        else if (crit.customFilters) columns.push({ colId: c - c1, customFilters: crit.customFilters });
        else colourFilters += 1;
      }
      out[ws.getSheetId()] = columns.length ? { ref: range.getA1Notation(), columns, hidden: f.getFilteredOutRows() } : range.getA1Notation();
    }
    return out;
  };
  const activeIndex = () => {
    const id = wb.getActiveSheet().getSheetId();
    return wb.getSheets().findIndex((s) => s.getSheetId() === id);
  };
  const state = () => {
    const got = collect(wb.save() as unknown as GridWorkbookData, book, baseline, ops, filters(), activeIndex(), INK);
    if (colourFilters) got.notes.push("A filter by colour is shown here but not kept in the file: Excel's filter by colour needs the file's own colours.");
    return got;
  };
  const measure = () => {
    const now = state();
    dirty = changedByPerson(opened, now.edits, ops);
    return now;
  };
  {
    const first = state();
    baseline = first.states;
    opened = first.edits;
  }

  let redraw: ReturnType<typeof setTimeout> | null = null;
  let check: ReturnType<typeof setTimeout> | null = null;
  const disposers = [
    api.addEvent(api.Event.BeforeCommandExecute, (e) => {
      if (REFUSED_COMMANDS.has(e.id)) {
        e.cancel = true;
        on.refused("Moving whole rows or columns by dragging isn't kept in the file here: cut and paste them, or insert and delete rows.");
      }
    }),
    api.addEvent(api.Event.CommandExecuted, (e) => {
      const op = opOf(e.id, e.params);
      if (op) ops.push(op);
      if (e.type !== MUTATION) return;
      if (redraw === null) {
        redraw = setTimeout(() => {
          redraw = null;
          listeners.forEach((fn) => fn());
        }, 120);
      }
      // whether that changed the workbook is measured on the workbook (`changedByPerson`),
      // never guessed from which command ran
      if (check) clearTimeout(check);
      check = setTimeout(() => {
        check = null;
        measure();
        on.change();
      }, 250);
    }),
    api.getFormula().calculationEnd(() => {
      // the formulas calculated while nobody changed anything (the file as opened): their
      // values are the workbook as opened, so a save carries only the sheets a person changed
      const now = state();
      if (!changedByPerson(opened, now.edits, ops)) baseline = now.states;
      listeners.forEach((fn) => fn());
    }),
  ];

  const selection = () => {
    const range = wb.getActiveSheet().getActiveRange?.();
    return range ?? null;
  };

  return {
    async collect() {
      let calculating = false;
      try {
        await api.getFormula().onCalculationResultApplied(5000);
      } catch {
        calculating = true;
      }
      const got = measure();
      if (calculating) got.notes.push("Some formulas were still calculating: they are saved with the values shown, and Excel calculates them again on opening.");
      return got;
    },
    saved(got) {
      baseline = got.states;
      opened = got.edits;
      ops.length = 0;
      dirty = false;
    },
    changed: () => dirty,
    undo: () => void api.undo(),
    redo: () => void api.redo(),
    sort(ascending) {
      const range = selection();
      if (!range) return "Select the cells to sort, with the column to sort by.";
      const col = range.getColumn();
      const ws = wb.getActiveSheet();
      const f = ws.getFilter();
      // the block the filter covers, under its header row; else the selected cells
      const block = f && range.getRow() >= f.getRange().getRow() ? ws.getRange(f.getRange().getRow() + 1, f.getRange().getColumn(), f.getRange().getHeight() - 1, f.getRange().getWidth()) : range;
      if (block.getHeight() < 2 && !f) return "Select the rows to sort (more than one), with the column to sort by.";
      block.sort({ column: col, ascending });
      return null;
    },
    filter() {
      const ws = wb.getActiveSheet();
      const f = ws.getFilter();
      if (f) {
        f.remove();
        return null;
      }
      const range = selection();
      if (!range) return "Select the table to filter, its header row first.";
      const target = range.getHeight() > 1 ? range : ws.getDataRange?.() ?? range;
      if (!target.createFilter()) return "A filter could not be set on those cells.";
      return null;
    },
    freeze() {
      const ws = wb.getActiveSheet();
      const range = selection();
      const rows = range ? range.getRow() : 1;
      ws.setFrozenRows(ws.getFrozenRows() === rows ? 0 : rows);
    },
    dispose() {
      if (redraw) clearTimeout(redraw);
      if (check) clearTimeout(check);
      disposers.forEach((d) => d.dispose());
      registered.dispose();
      hosts.delete(hostKey);
      univer.dispose();
    },
  };
}
