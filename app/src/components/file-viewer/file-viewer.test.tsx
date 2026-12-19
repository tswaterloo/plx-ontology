import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { GridSheet, WorkbookGridData } from "@/lib/api";
import { ApiError } from "@/lib/errors";

const api = vi.hoisted(() => ({
  getWorkbookGrid: vi.fn(), getGridRows: vi.fn(), getFilePages: vi.fn(), filePageImage: vi.fn(),
  browseSharePoint: vi.fn(), checkSharePointSave: vi.fn(), uploadArtifactToSharePoint: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

const docs = vi.hoisted(() => ({ openEditableDoc: vi.fn() }));
vi.mock("@/components/doc-editor/model", async (orig) => ({ ...(await orig<object>()), openEditableDoc: docs.openEditableDoc }));

import { FileViewer, viewOf } from "./file-viewer";
import { dpiFor } from "./page-viewer";
import { OpenInOffice, officeApp } from "./open-in-office";
import { SheetChart, formatValue, niceTicks, textWidth } from "./sheet-chart";

function sheet(rows: number, extra: Partial<GridSheet> = {}): GridSheet {
  const cells: GridSheet["cells"] = [
    [0, 0, "Quote lines", 1, "s"],
    [1, 0, "Item", 2, "s"],
    [1, 1, "Amount", 2, "s"],
    [0, 2, "9,999.00", 0, "n", "=SUM(B3:B452)"],
  ];
  for (let i = 0; i < rows; i++) cells.push([i + 2, 0, `MC${i}`, 0, "s"], [i + 2, 1, i === 0 ? "(1,234.50)" : "100.00", i === 0 ? 3 : 0, "n"]);
  return {
    name: "Lines",
    hidden: false,
    cells,
    cols: [{ from: 0, to: 0, px: 145 }],
    rows: [],
    merges: [[0, 0, 0, 1]],
    freeze: { rows: 2, cols: 0 },
    charts: [],
    pictures: [],
    notes: ["Conditional formatting (colour scales, data bars, rules) is not drawn in this view; the Pages view prints it."],
    gridlines: true,
    default_col_px: 64,
    default_row_px: 20,
    max_row: rows + 2,
    max_col: 2,
    ...extra,
  };
}

const book = (rows: number): WorkbookGridData => ({
  handle: "file:f_000000000000000000000001",
  name: "Lines.xlsx",
  active: 0,
  font: { name: "Calibri", size: 11 },
  styles: [{}, { b: true, sz: 14 }, { b: true, c: "FFFFFF", bg: "1F3864", ha: "center" }, { c: "FF0000" }],
  sheets: [sheet(rows), { ...sheet(0), name: "Old", hidden: true }],
});

describe("FileViewer", () => {
  beforeEach(() => vi.clearAllMocks());

  it("shows a file the way its kind is read: a workbook as sheets, office files and PDFs as pages", () => {
    expect(viewOf("Lines.xlsx")).toBe("sheet");
    expect(viewOf("export.csv")).toBe("sheet");
    expect(viewOf("Quote.pdf")).toBe("pages");
    expect(viewOf("Memo", "docx")).toBe("pages");
    expect(viewOf("Deck.pptx")).toBe("pages");
    expect(viewOf("photo.png")).toBeNull();
    // 12-18 walk: a Markdown file Ask made showed nothing of itself
    expect(viewOf("library-check.md")).toBe("text");
    expect(viewOf("notes", "txt")).toBe("text");
  });

  it("shows a Markdown file formatted as it reads, nothing typed into it, and a text file as its lines", async () => {
    docs.openEditableDoc.mockResolvedValue({ head: "file:f_1", doc: { kind: "markdown", blocks: [
      { id: "m1", node: { type: "heading", attrs: { level: 1 }, content: [{ type: "text", text: "Library check" }] } },
      { id: "m2", node: { type: "bulletList", content: [{ type: "listItem", content: [{ type: "paragraph", content: [{ type: "text", text: "Open it from Artifacts" }] }] }] } },
    ] } });
    const { unmount } = render(<FileViewer handle="file:f_000000000000000000000002" name="library-check.md" kind="md" />);
    const shown = await screen.findByTestId("md-view-content");
    expect(within(shown).getByRole("heading", { name: "Library check" })).toBeTruthy();
    expect(within(shown).getByText("Open it from Artifacts")).toBeTruthy();
    expect(shown.getAttribute("contenteditable")).toBe("false");
    expect(docs.openEditableDoc).toHaveBeenCalledWith("file:f_000000000000000000000002", expect.anything());
    unmount();
    docs.openEditableDoc.mockResolvedValue({ head: "file:f_3", doc: { kind: "text", body: [
      { t: "box", id: "b", paras: [{ css: "", runs: [{ text: "first line", b: false, i: false, u: false, css: "" }] },
                               { css: "", runs: [{ text: "second line", b: false, i: false, u: false, css: "" }] }] },
    ] } });
    render(<FileViewer handle="file:f_000000000000000000000003" name="notes.txt" />);
    expect((await screen.findByTestId("text-view-content")).textContent).toBe("first line\nsecond line");
  });

  it("says a Markdown file it could not read, with a retry, never a blank panel", async () => {
    docs.openEditableDoc.mockRejectedValue(new ApiError(503, "busy"));
    render(<FileViewer handle="file:f_000000000000000000000004" name="notes.md" />);
    expect((await screen.findByRole("alert")).textContent).toContain("could not be shown");
    expect(screen.getByRole("button", { name: "Try again" })).toBeTruthy();
  });

  it("lays a workbook out with its formats, merges and frozen header, and every row is reachable", async () => {
    api.getWorkbookGrid.mockResolvedValue(book(450));
    render(<FileViewer handle="file:f_000000000000000000000001" name="Lines.xlsx" />);
    const table = await screen.findByTestId("workbook-grid-table");
    const title = within(table).getByText("Quote lines").closest("td")!;
    expect(title.getAttribute("colspan")).toBe("2");
    const head = within(table).getByText("Item").closest("td")!;
    expect(head.style.backgroundColor).toBe("rgb(31, 56, 100)");
    expect(head.style.position).toBe("sticky");
    expect(within(table).getByText("(1,234.50)").closest("td")!.style.color).toBe("rgb(255, 0, 0)");
    // a formula's value is shown, its formula on hover as Excel's formula bar has it
    expect(within(table).getByText("9,999.00").closest("td")!.getAttribute("title")).toBe("=SUM(B3:B452) = 9,999.00");
    expect(screen.getByTestId("workbook-notes").textContent).toContain("Conditional formatting");
    // drawn in parts, never cut: show all reaches the last row
    expect(within(table).queryByText("MC449")).toBeNull();
    await userEvent.click(screen.getByTestId("workbook-show-all"));
    expect(within(table).getByText("MC449")).toBeTruthy();
    // a hidden sheet is listed as hidden
    expect(screen.getByTestId("workbook-tab-1").getAttribute("title")).toContain("hidden");
  });

  // 12-15 walk: an A1 title under frozen panes (2 columns, 4 rows) showed "10 mo": B1, frozen
  // and opaque at the same level, was drawn over the text Excel lets run across it
  it("lets a title in the frozen corner run over the empty frozen cells beside it, above them", async () => {
    const corner = sheet(0, {
      cells: [[0, 0, "10 most overdue customer invoices", 1, "s"], [4, 2, "x", 0, "s"]],
      cols: [{ from: 0, to: 0, px: 40 }], merges: [], freeze: { rows: 4, cols: 2 }, max_row: 5, max_col: 3,
    });
    api.getWorkbookGrid.mockResolvedValue({ ...book(0), sheets: [corner] });
    render(<FileViewer handle="file:f_000000000000000000000001" name="Lines.xlsx" />);
    const table = await screen.findByTestId("workbook-grid-table");
    const title = within(table).getByText("10 most overdue customer invoices");
    const a1 = title.closest("td")!;
    const b1 = a1.nextElementSibling as HTMLElement;
    expect(a1.style.overflow).toBe("visible");
    expect(parseFloat((title as HTMLElement).style.width)).toBeGreaterThan(40);   // runs past A's 40 px
    expect(Number(a1.style.zIndex)).toBeGreaterThan(Number(b1.style.zIndex));
  });

  it("reads the complete flat sheet and keeps the filter and formula when switching to the original grid", async () => {
    const user = userEvent.setup();
    const data = book(0);
    data.sheets = [sheet(0, {
      merges: [], freeze: { rows: 1, cols: 0 }, max_row: 3, max_col: 3,
      cells: [
        [0, 0, "Item", 2, "s"], [0, 1, "Ordered", 2, "s"], [0, 2, "Open", 2, "s"],
        [1, 0, "Caps", 0, "s"], [1, 1, "100", 0, "n"], [1, 2, "0", 0, "n"],
        [2, 0, "Jars", 0, "s"], [2, 1, "240", 0, "n"], [2, 2, "12", 0, "n", "=B3-228"],
      ],
    })];
    api.getWorkbookGrid.mockResolvedValue(data);
    render(<FileViewer reader handle={data.handle} name={data.name} />);
    const table = await screen.findByRole("table", { name: "Lines" });
    const values = () => within(table.querySelector("tbody")!).getAllByRole("cell").map((cell) => cell.textContent);
    expect(within(table.querySelector("thead")!).getAllByRole("cell").map((cell) => cell.textContent)).toEqual(["Item", "Ordered", "Open"]);
    expect(values()).toEqual(["Caps", "100", "0", "Jars", "240", "12"]);
    expect(within(table).getByText("12")).toHaveAttribute("title", "=B3-228 = 12");
    await user.type(screen.getByRole("textbox", { name: "Find rows" }), "jars");
    expect(values()).toEqual(["Jars", "240", "12"]);
    expect(within(table).getByRole("cell", { name: "Open" })).toBeVisible();

    const toggle = screen.getByRole("button", { name: "Original grid" });
    expect(toggle).toHaveAttribute("aria-pressed", "false");
    await user.click(toggle);
    expect(toggle).toHaveAttribute("aria-pressed", "true");
    const original = within(screen.getByTestId("workbook-grid-table"));
    expect(original.getByRole("columnheader", { name: "C" })).toBeVisible();
    expect(original.getByText("12").closest("td")).toHaveAttribute("data-formula", "=B3-228");
    expect(original.queryByText("Caps")).toBeNull();
    await user.click(toggle);
    expect(screen.getByRole("table", { name: "Lines" })).toHaveTextContent("Jars");
    expect(api.getWorkbookGrid).toHaveBeenCalledTimes(1);
  });

  it("keeps merged cells and anchored pictures in their original grids in the reader", async () => {
    const data = book(1);
    data.sheets = [
      sheet(1, { max_col: 3 }),
      sheet(1, { name: "Photo", max_col: 3, merges: [], pictures: [{
        src: "data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///ywAAAAAAQABAAACAUwAOw==",
        at: { row: 1, col: 1, row_off: 3, col_off: 4, width: 60, height: 15 },
      }] }),
    ];
    api.getWorkbookGrid.mockResolvedValue(data);
    render(<FileViewer reader handle={data.handle} name={data.name} />);
    const toggle = () => screen.queryByRole("button", { name: "Original grid" });
    expect((await screen.findByText("Quote lines")).closest("td")).toHaveAttribute("colspan", "2");
    expect(toggle()).toBeNull();
    await userEvent.click(screen.getByRole("tab", { name: "Photo" }));
    const picture = await within(screen.getByTestId("workbook-grid-scroll")).findByAltText("");
    // B2 follows the 44 × 22 grid headers, a 145px column and a 20px row.
    expect(picture).toHaveStyle({ left: "193px", top: "45px", width: "60px", height: "15px" });
    expect(toggle()).toBeNull();
  });

  it("reads a sheet's rows past the first answer window by window, every one", async () => {
    const full = sheet(450);
    const head = full.cells.filter(([r]) => r < 100);
    const rest = full.cells.filter(([r]) => r >= 100);
    api.getWorkbookGrid.mockResolvedValue({ ...book(0), sheets: [{ ...full, cells: head, more_from: 100 }] });
    api.getGridRows.mockImplementation(async (_h: string, _s: number, start: number, end: number) => ({
      cells: rest.filter(([r]) => r >= start && r < end),
      more_from: end < 452 ? end : null,
    }));
    render(<FileViewer handle="file:f_000000000000000000000001" name="Lines.xlsx" />);
    const table = await screen.findByTestId("workbook-grid-table");
    await userEvent.click(screen.getByTestId("workbook-show-all"));
    await waitFor(() => expect(within(table).getByText("MC449")).toBeTruthy());
    expect(api.getGridRows.mock.calls[0].slice(1, 4)).toEqual([0, 100, 2100]);
  });

  it("finds rows and keeps the frozen header", async () => {
    api.getWorkbookGrid.mockResolvedValue(book(10));
    render(<FileViewer handle="file:f_000000000000000000000001" name="Lines.xlsx" />);
    await screen.findByTestId("workbook-grid-table");
    await userEvent.type(screen.getByTestId("workbook-filter"), "MC7");
    const table = screen.getByTestId("workbook-grid-table");
    expect(within(table).getByText("MC7")).toBeTruthy();
    expect(within(table).queryByText("MC6")).toBeNull();
    expect(within(table).getByText("Item")).toBeTruthy();
  });

  it("says why a workbook or a file's pages are not shown, never a blank", async () => {
    api.getWorkbookGrid.mockRejectedValue(new ApiError(422, "too_large", undefined, "That workbook unpacks to 2048 MiB."));
    render(<FileViewer handle="file:f_000000000000000000000001" name="Big.xlsx" />);
    expect((await screen.findByTestId("workbook-grid-error")).textContent).toContain("2048 MiB");
    api.getFilePages.mockRejectedValue(new ApiError(503, "no_sandbox", undefined, "Its pages can't be printed on this server."));
    render(<FileViewer handle="file:f_000000000000000000000002" name="Memo.docx" fallback={<p>the text</p>} />);
    expect((await screen.findByTestId("page-viewer-error")).textContent).toContain("can't be printed");
    expect(screen.getByText("the text")).toBeTruthy();
  });

  it("lists every page and draws each at the zoom's resolution", async () => {
    api.getFilePages.mockResolvedValue({ handle: "file:x", name: "Quote.pdf", kind: "pdf", pages: 3, width_pt: 612, height_pt: 792 });
    api.filePageImage.mockResolvedValue(new Blob(["png"]));
    render(<FileViewer handle="file:f_000000000000000000000003" name="Quote.pdf" />);
    await waitFor(() => expect(screen.getAllByTestId("file-page")).toHaveLength(3));
    expect(screen.getByText("of 3")).toBeTruthy();
    expect(dpiFor(612, 612, 1)).toBe(72);
    expect(dpiFor(612, 612, 2)).toBe(160);
    expect(dpiFor(5000, 612, 2)).toBe(288);
  });
});

describe("SheetChart", () => {
  const names = ["SIDIA INC (SIDIA01)", "DANDYLION PET INC (DLION01)", "Soapbox Soaps, LLC (SOAPB11)"];
  const series = [{ name: "Net revenue", categories: names, values: ["279529.24", "69128.26", "325473.02"], kind: "bar", stacked: false }];

  it("gives category names the room they need: whole names, never cut to a fixed length (12-14 'A INC (S')", () => {
    render(<SheetChart title="Top customers" kind="bar" series={series} width={620} height={300} dress={{ reverse: true, value_format: "#,##0", data_labels: true, legend: null }} />);
    const svg = screen.getByTestId("sheet-chart");
    const shown = Array.from(svg.querySelectorAll("text")).map((t) => Array.from(t.querySelectorAll("tspan")).map((s) => s.textContent).join(" ") || t.lastChild?.textContent || "");
    for (const n of names) expect(shown.join("|")).toContain(n);
    // the value labels as the workbook formats them; no legend when the chart has none
    expect(shown).toContain("279,529");
    expect(svg.querySelectorAll("rect[rx]").length).toBe(0);
  });

  it("draws the first category on top only when the axis runs maxMin, as Excel does", () => {
    const tops = (reverse: boolean) => {
      const { unmount } = render(<SheetChart title="" kind="bar" series={series} width={500} height={240} dress={{ reverse }} />);
      const bars = Array.from(screen.getByTestId("sheet-chart").querySelectorAll("rect")).map((r) => Number(r.getAttribute("y")));
      unmount();
      return bars;
    };
    expect(tops(true)[0]).toBeLessThan(tops(true)[2]);
    expect(tops(false)[0]).toBeGreaterThan(tops(false)[2]);
  });

  // every label of a chart as shown (its lines joined), and what is drawn past the chart's edges
  const labelsOf = (svg: Element) =>
    Array.from(svg.querySelectorAll("text")).map((t) => {
      const spans = Array.from(t.querySelectorAll("tspan")).map((x) => x.textContent ?? "");
      return spans.length ? spans.join(" ") : (t.lastChild?.textContent ?? "");
    });
  const whole = (shown: string[], name: string) => shown.some((s) => s.replace(/\s+/g, "") === name.replace(/\s+/g, ""));
  const long = ["LTF Club Operations Company Canada, Inc.", "No Pong Natural Products Ltd. C/O WIZMO", "Miracle 10/Plastic Surgery Clinic", "Dandylion Pet INC", "SIDIA"];
  const vals = ["54425", "41718", "27296", "78490", "100000"];

  it("shows every label whole in a small chart: names, title and legend wrapped or smaller, never cut (12-15 'dylion Pe')", () => {
    for (const kind of ["bar", "column"]) {
      const two = [
        { name: "Invoiced revenue before tax (CAD)", categories: long, values: vals, kind, stacked: false },
        { name: "Credit notes tied to orders (CAD)", categories: long, values: vals, kind, stacked: false },
        { name: "Net revenue after all credit notes (CAD)", categories: long, values: vals, kind, stacked: false },
      ];
      const { unmount } = render(
        <SheetChart title="Invoiced revenue, top 10 customers by net revenue after credit notes (CAD)" kind={kind} series={two} width={320} height={240} dress={{ legend: "b" }} />,
      );
      const svg = screen.getByTestId("sheet-chart");
      const shown = labelsOf(svg);
      expect(shown.join("|")).not.toContain("…");
      for (const n of long) expect(whole(shown, n), `${kind}: ${n}`).toBe(true);
      for (const s of two) expect(whole(shown, s.name), `${kind} legend: ${s.name}`).toBe(true);
      expect(whole(shown, "Invoiced revenue, top 10 customers by net revenue after credit notes (CAD)")).toBe(true);
      unmount();
    }
  });

  it("keeps labels inside the chart: a turned name's start and the value axis's last tick", () => {
    const { unmount } = render(<SheetChart title="" kind="column" series={[{ name: "", categories: long, values: vals, kind: "column", stacked: false }]} width={360} height={260} />);
    const first = Array.from(screen.getByTestId("sheet-chart").querySelectorAll("text[transform]"))[0];
    const lines = Array.from(first.querySelectorAll("tspan")).map((t) => textWidth(t.textContent ?? "", Number(first.getAttribute("font-size"))));
    expect(Number(first.getAttribute("x")) - Math.max(...lines) * Math.SQRT1_2).toBeGreaterThanOrEqual(0);
    unmount();
    render(<SheetChart title="" kind="bar" series={[{ name: "", categories: long, values: vals, kind: "bar", stacked: false }]} width={360} height={260} />);
    const ticks = Array.from(screen.getByTestId("sheet-chart").querySelectorAll("text[font-size='10'][text-anchor='middle']"));
    const last = ticks[ticks.length - 1];
    expect(Number(last.getAttribute("x")) + textWidth(last.textContent ?? "", 10) / 2).toBeLessThanOrEqual(360);
  });

  it("prints numbers by the chart's own Excel format, and rounds its axis", () => {
    expect(formatValue(279529.24, "#,##0")).toBe("279,529");
    expect(formatValue(279529.24, '#,##0,"K"')).toBe("280K");
    expect(formatValue(0.356, "0.0%")).toBe("35.6%");
    expect(formatValue(1234.5, '"$"#,##0.00')).toBe("$1,234.50");
    expect(formatValue(125000, "", true)).toBe("125K");
    expect(niceTicks(0, 325473, 8)).toEqual([0, 50000, 100000, 150000, 200000, 250000, 300000, 350000]);
  });
});

describe("OpenInOffice", () => {
  beforeEach(() => vi.clearAllMocks());
  const doc = { name: "Revenue.xlsx", kind: "xlsx", download_url: "/api/instruct/files/f_000000000000000000000001" };

  it("is offered only for files Office opens online", () => {
    expect(officeApp("a.xlsx")).toBe("Excel");
    expect(officeApp("Memo", "docx")).toBe("Word");
    expect(officeApp("Deck.pptx")).toBe("PowerPoint");
    expect(officeApp("a.csv")).toBeNull();
    expect(officeApp("a.pdf")).toBeNull();
  });

  it("saves nothing until the person confirms, then saves to their own OneDrive and opens it there", async () => {
    const tab = { opener: {}, document: { title: "", body: { textContent: "" } }, location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    api.browseSharePoint.mockResolvedValue({ kind: "libraries", total: 2, next_offset: null, libraries: [
      { drive_id: "team", folder_id: "root1", site: "Sales", library: "Documents", personal: false, folders: 3 },
      { drive_id: "mine", folder_id: "root2", site: "OneDrive", library: "Documents", personal: true, folders: 1 },
    ] });
    api.checkSharePointSave.mockResolvedValue({ status: "ok", reason: "", message: "", retry: false, taken: true, free_name: "Revenue (2).xlsx" });
    api.uploadArtifactToSharePoint.mockResolvedValue({ status: "saved", reason: "", message: "", retry: false, web_url: "https://contoso-my.sharepoint.com/x/Revenue.xlsx" });
    render(<OpenInOffice doc={doc} />);
    await userEvent.click(screen.getByTestId("open-in-office"));
    expect(api.uploadArtifactToSharePoint).not.toHaveBeenCalled();
    await userEvent.click(screen.getByTestId("open-in-office-go"));
    await waitFor(() => expect(tab.location.href).toBe("https://contoso-my.sharepoint.com/x/Revenue.xlsx"));
    expect(api.uploadArtifactToSharePoint).toHaveBeenCalledWith(expect.objectContaining({
      drive_id: "mine", folder_id: "root2", name: "Revenue (2).xlsx", confirm: true, artifact_id: "f_000000000000000000000001",
    }));
    expect(tab.opener).toBeNull();
    open.mockRestore();
  });

  it("with no OneDrive of their own, says so, writes nothing and closes the tab it opened", async () => {
    const tab = { opener: {}, document: { title: "", body: { textContent: "" } }, location: { href: "" }, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(tab as unknown as Window);
    api.browseSharePoint.mockResolvedValue({ kind: "libraries", total: 1, next_offset: null, libraries: [
      { drive_id: "team", folder_id: "root1", site: "Sales", library: "Documents", personal: false, folders: 3 },
    ] });
    render(<OpenInOffice doc={doc} />);
    await userEvent.click(screen.getByTestId("open-in-office"));
    await userEvent.click(screen.getByTestId("open-in-office-go"));
    expect(await screen.findByTestId("open-in-office-failed")).toHaveTextContent("OneDrive isn't reachable");
    expect(api.uploadArtifactToSharePoint).not.toHaveBeenCalled();
    expect(tab.close).toHaveBeenCalled();
    open.mockRestore();
  });
});
