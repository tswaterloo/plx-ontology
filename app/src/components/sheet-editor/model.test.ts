import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";
import { OFFICE_TWINS, officeFontTwin } from "@/lib/office-fonts";
import { bookFonts, changedByPerson, collect, liveSeries, opOf, parseRef, REFUSED_COMMANDS, toWorkbook, xfOf, gridStyle, type EditableWorkbook, type GridWorkbookData } from "./model";

function book(): EditableWorkbook {
  return {
    handle: "file:f_000000000000000000000001",
    head: "file:f_000000000000000000000001",
    name: "November revenue by customer.xlsx",
    kind: "xlsx",
    editable: true,
    download_url: "/api/instruct/files/f_000000000000000000000001",
    font: { name: "Calibri", size: 11 },
    styles: [{}, { b: true, bg: "1F3864", c: "FFFFFF", bb: "2px solid #000000" }, {}],
    formats: ["General", "General", '"$"#,##0.00'],
    active: 0,
    versions: [{ handle: "file:f_000000000000000000000001", at: null, saved: false }],
    sheets: [
      {
        id: "s0",
        name: "Revenue",
        hidden: false,
        editable: true,
        cells: [
          [0, 0, "s", "Customer", null, 1],
          [0, 1, "s", "Amount", null, 1],
          [1, 0, "s", "Acme", null, 0],
          [1, 1, "n", 1000, null, 2],
          [2, 0, "s", "00123", null, 0],
          [2, 1, "n", 1100, null, 2],
          [3, 1, "n", 2100, "SUM(B2:B3)", 2],
          [4, 0, "b", true, null, 0],
        ],
        cols: [{ from: 0, to: 0, px: 180 }],
        rows: [{ i: 0, px: 32 }],
        merges: [],
        freeze: { rows: 1, cols: 0 },
        charts: [],
        notes: [],
        gridlines: true,
        default_col_px: 64,
        default_row_px: 20,
        max_row: 5,
        max_col: 2,
        filter: "A1:B3",
      },
      { id: "s1", name: "Notes", hidden: false, editable: true, cells: [], cols: [], rows: [], merges: [], freeze: { rows: 0, cols: 0 }, charts: [], notes: [], gridlines: true, default_col_px: 64, default_row_px: 20, max_row: 0, max_col: 0, filter: null },
    ],
  };
}

const filters = { s0: "A1:B3", s1: null };

describe("the editable grid's data", () => {
  it("opens each cell with its value, formula and the file's own format, text that reads as a number kept text", () => {
    const wb = toWorkbook(book(), "u1");
    const cells = wb.sheets.s0.cellData!;
    expect(cells[1][1]).toEqual({ s: "x2", custom: { xf: 2 }, v: 1000, t: 2 });
    expect(cells[3][1]).toEqual({ s: "x2", custom: { xf: 2 }, v: 2100, t: 2, f: "=SUM(B2:B3)" });
    expect(cells[2][0]).toMatchObject({ v: "00123", t: 4 });
    expect(cells[4][0]).toMatchObject({ v: 1, t: 3 });
    expect(wb.styles.x1).toMatchObject({ bl: 1, bg: { rgb: "#1F3864" }, cl: { rgb: "#FFFFFF" }, bd: { b: { s: 8 } } });
    expect(wb.styles.x2).toMatchObject({ n: { pattern: '"$"#,##0.00' } });
    expect(wb.sheets.s0.freeze).toEqual({ xSplit: 0, ySplit: 1, startRow: 1, startColumn: -1 });
    expect(wb.sheets.s0.columnData![0]).toEqual({ w: 180 });
    expect(wb.sheetOrder).toEqual(["s0", "s1"]);
  });

  it("saves an unchanged sheet by its name only and a changed one whole, with every move in order", () => {
    const b = book();
    const wb = toWorkbook(b, "u1");
    const opened = collect(wb, b, null, [], filters);
    const again = collect(wb, b, opened.states, [], filters);
    expect(again.payload.sheets).toEqual([
      { id: "s0", name: "Revenue", hidden: false },
      { id: "s1", name: "Notes", hidden: false },
    ]);
    // a value typed and the total recalculated by the grid
    const edited = structuredClone(wb) as GridWorkbookData;
    edited.sheets.s0.cellData![1][1] = { s: "x2", custom: { xf: 2 }, v: 1500, t: 2 };
    edited.sheets.s0.cellData![3][1] = { s: "x2", custom: { xf: 2 }, v: 2600, t: 2, f: "=SUM(B2:B3)" };
    const ops = [opOf("sheet.mutation.insert-row", { subUnitId: "s0", range: { startRow: 5, endRow: 6, startColumn: 0, endColumn: 25 } })!];
    const saved = collect(edited, b, opened.states, ops, filters);
    const [rev, notes] = saved.payload.sheets as Record<string, unknown>[];
    expect(notes).toEqual({ id: "s1", name: "Notes", hidden: false });
    expect(rev.cells).toContainEqual([1, 1, "n", 1500, null, 2]);
    expect(rev.cells).toContainEqual([3, 1, "n", 2600, "SUM(B2:B3)", 2]);
    expect(rev.cells).toContainEqual([2, 0, "s", "00123", null, 0]);
    expect(rev.cells).toContainEqual([4, 0, "b", true, null, 0]);
    expect(rev.freeze).toEqual({ rows: 1, cols: 0 });
    expect(rev.filter).toBe("A1:B3");
    expect(saved.payload.ops).toEqual([{ op: "insert_rows", sheet: "s0", at: 5, n: 2 }]);
    expect(saved.restyled).toBe(0);
  });

  it("opening is not a change: the formulas calculated again are not a person's edit; a value, a formula or a row is", () => {
    const b = book();
    const wb = toWorkbook(b, "u1") as GridWorkbookData;
    const opened = collect(wb, b, null, [], filters);
    // the grid's own calculation on opening: the total a rounding apart from the file's
    const calculated = structuredClone(wb);
    calculated.sheets.s0.cellData![3][1] = { ...calculated.sheets.s0.cellData![3][1], v: 2100.0000000000005 };
    const after = collect(calculated, b, opened.states, [], filters);
    expect(changedByPerson(opened.edits, after.edits, [])).toBe(false);
    // ... and a save of it carries that sheet's recalculated values (the file's are stale)
    expect(after.payload.sheets[0]).toHaveProperty("cells");
    // a value typed into a cell the total reads
    const typed = structuredClone(calculated);
    typed.sheets.s0.cellData![1][1] = { ...typed.sheets.s0.cellData![1][1], v: 1500 };
    expect(changedByPerson(opened.edits, collect(typed, b, opened.states, [], filters).edits, [])).toBe(true);
    // the total's formula changed
    const formula = structuredClone(calculated);
    formula.sheets.s0.cellData![3][1] = { ...formula.sheets.s0.cellData![3][1], f: "=SUM(B2:B2)" };
    expect(changedByPerson(opened.edits, collect(formula, b, opened.states, [], filters).edits, [])).toBe(true);
    // a formula typed over with a number
    const constant = structuredClone(calculated);
    constant.sheets.s0.cellData![3][1] = { s: "x2", custom: { xf: 2 }, v: 2100, t: 2 };
    expect(changedByPerson(opened.edits, collect(constant, b, opened.states, [], filters).edits, [])).toBe(true);
    // a row inserted, a sheet added
    const op = opOf("sheet.mutation.insert-row", { subUnitId: "s0", range: { startRow: 5, endRow: 5, startColumn: 0, endColumn: 25 } })!;
    expect(changedByPerson(opened.edits, after.edits, [op])).toBe(true);
    expect(changedByPerson(opened.edits, { ...after.edits, k1: "{}" }, [])).toBe(true);
  });

  it("draws the file's own font by its name (its open twin where the computer lacks it), a font with no twin with a sans-serif after it, never the browser's serif default", () => {
    const b = book();
    b.styles[1] = { ...b.styles[1], f: "Cambria", i: true };
    b.styles[2] = { f: "Aptos Narrow" };
    const wb = toWorkbook(b, "u1");
    // an Office font is a face of the page: the computer's own Calibri, else Carlito (office-fonts.css)
    expect(wb.styles.x0?.ff).toBe("Calibri");
    expect(wb.styles.x1?.ff).toBe("Cambria");
    // a font with no open twin: a sans-serif one the app carries
    expect(wb.styles.x2?.ff).toBe('"Aptos Narrow", Arimo, sans-serif');
    const none = book();
    none.font = {};
    expect(toWorkbook(none, "u1").styles.x0?.ff).toBe("Calibri");
    for (const ff of Object.values(wb.styles).map((s) => String(s?.ff))) expect(officeFontTwin(ff) !== null || /, sans-serif$/.test(ff)).toBe(true);
    // every Office name with a twin is a face of the page in each weight and slant, the computer's own font first
    const css = fs.readFileSync(path.join(__dirname, "../../lib/office-fonts.css"), "utf8");
    for (const [office, twin] of Object.entries(OFFICE_TWINS)) {
      for (const [weight, style, suffix] of [["400", "normal", ""], ["700", "italic", " Bold Italic"]]) {
        expect(css).toContain(`font-family: "${office}";\n  font-style: ${style};\n  font-weight: ${weight};\n  font-display: swap;\n  src: local("${office}${suffix}")`);
      }
      expect(css).toContain(`@fontsource/${twin.toLowerCase()}/files/`);
    }
    // the faces loaded before the grid draws: each family in the weight and slant it is used in
    const { fonts, text } = bookFonts(b);
    expect(fonts).toEqual(
      expect.arrayContaining([
        { family: "Calibri", bold: false, italic: false },
        { family: "Cambria", bold: true, italic: true },
      ]),
    );
    expect(text).toContain("C");
    expect(text).toContain("0");
  });

  it("a sheet added in the grid is saved as new; a sheet removed is left out", () => {
    const b = book();
    const wb = toWorkbook(b, "u1") as GridWorkbookData;
    const opened = collect(wb, b, null, [], filters);
    wb.sheetOrder = ["s0", "k3"];
    wb.sheets.k3 = { id: "k3", name: "Working", cellData: { 0: { 0: { v: "=Revenue!B2*2", t: 1 } } } };
    delete wb.sheets.s1;
    const saved = collect(wb, b, opened.states, [], filters);
    expect(saved.payload.sheets.map((s) => [s.id, s.new ?? false])).toEqual([["s0", false], ["k3", true]]);
    expect(saved.payload.deleted).toEqual(["s1"]);
  });

  it("formatting a person gives a cell is saved in the file's words and is a change; what a cell format cannot hold is said", () => {
    const b = book();
    const known = b.styles.map((s, i) => gridStyle(s, b.formats[i], b.font));
    const styles = { x0: known[0], x1: known[1], x2: known[2] };
    expect(xfOf("x2", styles, known).xf).toBe(2);
    expect(xfOf({ ...known[0], n: { pattern: "m/d/yyyy" } }, styles, known).xf).toEqual([0, "m/d/yyyy"]);
    const wb = toWorkbook(b, "u1") as GridWorkbookData;
    const opened = collect(wb, b, null, [], filters, undefined, "#1B1C1F");
    // a cell of the file made bold and red with a fill, a border and centred
    wb.sheets.s0.cellData![1][0] = { v: "Acme", t: 1, custom: { xf: 0 }, s: { ...known[0], bl: 1, cl: { rgb: "#ff0000" }, bg: { rgb: "rgb(255, 242, 204)" }, bd: { b: { s: 8, cl: { rgb: "#000000" } } }, ht: 2 } };
    // a cell the grid made, italic
    wb.sheets.s0.cellData![9] = { 0: { v: "Note", t: 1, s: { ...known[0], it: 1 } } };
    // a cell of the file the grid's editor restamped (its text colour): keeps its own format
    wb.sheets.s0.cellData![1][1] = { v: 1500, t: 2, s: { ...known[2], cl: { rgb: "#1B1C1F" } }, custom: { xf: 2 } };
    // a date typed into a cell of the file: its own format with the date's number format
    wb.sheets.s0.cellData![2][1] = { v: 46357, t: 2, s: { ...known[2], n: { pattern: "m/d/yyyy" } }, custom: { xf: 2 } };
    // a cell typed into an empty place: only the editor's own ink on it, the default format
    wb.sheets.s0.cellData![9][1] = { v: "checked", t: 1, s: { cl: { rgb: "#1B1C1F" } } };
    const saved = collect(wb, b, opened.states, [], filters, undefined, "#1B1C1F");
    const cells = (saved.payload.sheets[0] as { cells: unknown[] }).cells;
    expect(cells).toContainEqual([1, 0, "s", "Acme", null, [0, null, { f: "Calibri", sz: 11, b: true, c: "FF0000", bg: "FFF2CC", bb: "2px solid #000000", ha: "center" }]]);
    expect(cells).toContainEqual([9, 0, "s", "Note", null, [0, null, { f: "Calibri", sz: 11, i: true }]]);
    expect(cells).toContainEqual([9, 1, "s", "checked", null, 0]);
    expect(cells).toContainEqual([1, 1, "n", 1500, null, 2]);
    expect(cells).toContainEqual([2, 1, "n", 46357, null, [2, "m/d/yyyy"]]);
    expect(saved.restyled).toBe(0);
    expect(saved.notes).toEqual([]);
    // a cell of the file the grid re-styled on its own (the same look under another id) is not a change
    const restyledByGrid = toWorkbook(b, "u1") as GridWorkbookData;
    restyledByGrid.styles.grid1 = { ...known[1] };
    restyledByGrid.sheets.s0.cellData![0][0] = { ...restyledByGrid.sheets.s0.cellData![0][0], s: "grid1" };
    restyledByGrid.sheets.s0.cellData![0][1] = { ...restyledByGrid.sheets.s0.cellData![0][1], s: { ...known[1] } };
    expect(changedByPerson(opened.edits, collect(restyledByGrid, b, opened.states, [], filters).edits, [])).toBe(false);
    // formatting alone is a change a person made
    const boldOnly = toWorkbook(b, "u1") as GridWorkbookData;
    boldOnly.sheets.s0.cellData![1][0] = { ...boldOnly.sheets.s0.cellData![1][0], s: { ...known[0], bl: 1 } };
    expect(changedByPerson(opened.edits, collect(boldOnly, b, opened.states, [], filters).edits, [])).toBe(true);
    // what no cell format holds (vertical text) is said, the rest kept
    const vertical = toWorkbook(b, "u1") as GridWorkbookData;
    vertical.sheets.s0.cellData![1][0] = { ...vertical.sheets.s0.cellData![1][0], s: { ...known[0], bl: 1, tr: { a: 0, v: 1 } } };
    const said = collect(vertical, b, opened.states, [], filters);
    expect(said.restyled).toBe(1);
    expect(said.notes[0]).toContain("vertical text");
    expect((said.payload.sheets[0] as { cells: unknown[] }).cells).toContainEqual([1, 0, "s", "Acme", null, [0, null, { f: "Calibri", sz: 11, b: true }]]);
  });

  it("a filter's criteria open in the grid's own count of columns, and the rows they hide are the filter's", () => {
    const b = book();
    b.sheets[0].filter = "B1:C5";
    b.sheets[0].filter_columns = [{ colId: 1, customFilters: { customFilters: [{ operator: "greaterThan", val: "1100" }] } }, { colId: 0, unread: "colorFilter" }];
    b.sheets[0].rows = [{ i: 0, px: 32 }, { i: 2, hidden: true }, { i: 9, hidden: true }];
    const wb = toWorkbook(b, "u1");
    const filter = JSON.parse(wb.resources!.find((r) => r.name === "SHEET_FILTER_PLUGIN")!.data);
    expect(filter.s0).toEqual({ ref: { startRow: 0, startColumn: 1, endRow: 4, endColumn: 2 }, filterColumns: [{ colId: 2, customFilters: { customFilters: [{ operator: "greaterThan", val: "1100" }] } }] });
    expect(wb.sheets.s0.rowData![2]).toEqual({});        // hidden by the filter: the filter shows it again
    expect(wb.sheets.s0.rowData![9]).toEqual({ hd: 1 }); // hidden by hand, outside the filter
    const crit = { ref: "B1:C5", columns: [{ colId: 1, customFilters: { customFilters: [{ operator: "greaterThan", val: 1100 }] } }], hidden: [2] };
    const saved = collect(wb, b, null, [], { s0: crit, s1: null });
    expect((saved.payload.sheets[0] as Record<string, unknown>).filter).toEqual(crit);
  });

  it("moving whole rows or columns is refused; only inserts and deletes are moves", () => {
    expect(REFUSED_COMMANDS.has("sheet.command.move-rows")).toBe(true);
    expect(opOf("sheet.mutation.move-rows", { subUnitId: "s0", range: { startRow: 1, endRow: 1, startColumn: 0, endColumn: 0 } })).toBeNull();
    expect(opOf("sheet.mutation.remove-col", { subUnitId: "s0", range: { startRow: 0, endRow: 999, startColumn: 2, endColumn: 3 } })).toEqual({ op: "delete_cols", sheet: "s0", at: 2, n: 2 });
  });

  it("a chart is drawn from the cells it plots as they are now", () => {
    expect(parseRef("'Nov 2026'!$A$2:$A$4")).toEqual({ sheet: "Nov 2026", r1: 1, c1: 0, r2: 3, c2: 0 });
    expect(parseRef("Revenue!$B$2:$B$4,Revenue!$D$2")).toBeNull();
    const s = { name: "Amount", categories: ["A", "B"], values: ["1", "2"], kind: "bar", stacked: false, refs: { name: "", categories: "Revenue!$A$2:$A$3", values: "Revenue!$B$2:$B$3" } };
    const got = liveSeries(s, (r, numbers) => (numbers ? ["10", "20"] : r.sheet === "Revenue" ? ["Acme", "Borealis"] : null));
    expect([got.categories, got.values, got.name]).toEqual([["Acme", "Borealis"], ["10", "20"], "Amount"]);
  });
});
