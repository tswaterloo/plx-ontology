import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { GridSheet, WorkbookGridData } from "@/lib/api";
import { ApiError } from "@/lib/errors";

const api = vi.hoisted(() => ({ getWorkbookGrid: vi.fn(), getGridRows: vi.fn(), getFilePages: vi.fn(), filePageImage: vi.fn() }));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import { FileViewer, viewOf } from "./file-viewer";
import { dpiFor } from "./page-viewer";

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
