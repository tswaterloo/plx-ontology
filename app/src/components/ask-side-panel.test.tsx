import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { WorkbookGridData } from "@/lib/api";

const api = vi.hoisted(() => ({
  getWorkbookGrid: vi.fn(),
  getSharePointFolders: vi.fn(),
  uploadArtifactToSharePoint: vi.fn(),
  saveInsight: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import type { CanvasArtifact } from "./ask-answer-helpers";
import { AskSidePanelContent } from "./ask-side-panel";

const PREVIEW: WorkbookGridData = {
  handle: "file:f_0123456789abcdef01234567",
  name: "Robertet Sage AP and Stork Freight - Sidia fragrance 2025-2026.xlsx",
  active: 0,
  font: { name: "Calibri", size: 11 },
  styles: [{}],
  sheets: [
    {
      name: "Summary",
      hidden: false,
      cells: [[0, 0, "Vendor", 0, "s"], [0, 1, "Amount", 0, "s"], [1, 0, "Robertet", 0, "s"], [1, 1, "5677.65", 0, "n"]],
      cols: [],
      rows: [],
      merges: [],
      freeze: { rows: 0, cols: 0 },
      charts: [],
      pictures: [],
      notes: [],
      gridlines: true,
      default_col_px: 64,
      default_row_px: 20,
      max_row: 2,
      max_col: 2,
    },
  ],
};

const DOC_ARTIFACT: CanvasArtifact = {
  id: "doc-robertet",
  kind: "document",
  title: "Robertet Sage AP and Stork Freight - Sidia fragrance 2025-2026.xlsx",
  subtitle: "Generated file · 8 KB",
  question: "Reconcile Robertet Sage AP",
  cited: [
    {
      about: "Vendor invoices",
      as_of: "2026-12-03",
      query: "SELECT vendor, amount FROM ap_ledger",
      records: 1,
      columns: ["vendor", "amount"],
      rows: [["Robertet", "5677.65"]],
    },
  ],
  // a chart the answer drew carries its statement (for pinning); the panel never shows it
  charts: [
    { kind: "bar", title: "Vendor totals", labels: ["Robertet"], series: [{ name: "amount", values: [5677.65] }],
      sql: "SELECT vendor, sum(amount) FROM ap_ledger GROUP BY 1" },
  ] as unknown as CanvasArtifact["charts"],
  documents: [
    {
      name: "Robertet Sage AP and Stork Freight - Sidia fragrance 2025-2026.xlsx",
      kind: "xlsx",
      size: 8192,
      download_url: "/api/instruct/files/f_0123456789abcdef01234567",
    },
  ],
};

describe("AskSidePanelContent lightbox, 2-row header, and clipboard safety", () => {
  beforeEach(() => {
    document.body.style.overflow = "";
    api.getWorkbookGrid.mockReset().mockResolvedValue(PREVIEW);
    api.getSharePointFolders.mockReset().mockResolvedValue({
      folders: [{ path: "Shared Documents/Finance", label: "Finance", file_count: 3 }],
    });
  });

  afterEach(() => {
    cleanup();
    document.body.style.overflow = "";
  });

  it("uses a clean 2-row document drawer header: filename + meta + Expand/Close on row 1 and SharePoint/Download/More on row 2", async () => {
    render(<AskSidePanelContent artifact={DOC_ARTIFACT} onClose={() => undefined} />);
    await screen.findByTestId("workbook-grid");

    const row1 = screen.getByTestId("side-panel-header-row-1");
    const row2 = screen.getByTestId("side-panel-actions");
    expect(row1).not.toContainElement(row2);

    // Row 1 holds the full-width filename + metadata alongside Expand & Close
    expect(within(row1).getByRole("heading", { name: DOC_ARTIFACT.title })).toBeInTheDocument();
    await waitFor(() =>
      expect(within(row1).getByTestId("side-panel-meta")).toHaveTextContent("1 sheet · 8 KB"),
    );
    expect(within(row1).getByTestId("side-panel-expand")).toBeInTheDocument();
    expect(within(row1).getByTestId("close-side-panel")).toBeInTheDocument();
    expect(within(row1).queryByTestId("spreadsheet-save-sharepoint")).toBeNull();
    expect(within(row1).queryByTestId("spreadsheet-download")).toBeNull();

    // Row 2 holds Save to SharePoint, Download, and ··· More
    expect(within(row2).getByTestId("spreadsheet-save-sharepoint")).toBeInTheDocument();
    expect(within(row2).getByTestId("spreadsheet-download")).toBeInTheDocument();
    expect(within(row2).getByTestId("side-panel-more-btn")).toBeInTheDocument();
  });

  it("moves focus into the expanded lightbox, locks body scroll, restores focus + scroll on close, and keeps nested Escape scoped to inner menus/popovers", async () => {
    const user = userEvent.setup();
    render(<AskSidePanelContent artifact={DOC_ARTIFACT} onClose={() => undefined} />);
    await screen.findByTestId("workbook-grid");

    const expandBtn = screen.getByTestId("side-panel-expand");
    await user.click(expandBtn);

    const lightbox = await screen.findByTestId("side-panel-lightbox");
    expect(document.body.style.overflow).toBe("hidden");
    expect(lightbox.contains(document.activeElement)).toBe(true);

    // Open ··· More inside the lightbox -> Escape closes ONLY the menu, NOT the lightbox
    await user.click(within(lightbox).getByTestId("side-panel-more-btn"));
    expect(within(lightbox).getByTestId("side-panel-more-menu")).toBeInTheDocument();

    await user.keyboard("{Escape}");
    expect(within(lightbox).queryByTestId("side-panel-more-menu")).toBeNull();
    expect(screen.getByTestId("side-panel-lightbox")).toBeInTheDocument();

    // Open Save to SharePoint inside the lightbox -> Escape closes ONLY the SharePoint popover, NOT the lightbox
    await user.click(within(lightbox).getByTestId("spreadsheet-save-sharepoint"));
    expect(await screen.findByTestId("sharepoint-upload-popover")).toBeInTheDocument();

    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("sharepoint-upload-popover")).toBeNull());
    expect(screen.getByTestId("side-panel-lightbox")).toBeInTheDocument();

    // Next Escape closes the lightbox, unlocks body scroll, and restores focus to the Expand button
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("side-panel-lightbox")).toBeNull());
    expect(document.body.style.overflow).toBe("");
    expect(document.activeElement).toBe(expandBtn);
  });

  it("restores body scroll cleanly if unmounted while expanded, and offers no statement to show", async () => {
    const user = userEvent.setup();
    const { unmount } = render(<AskSidePanelContent artifact={DOC_ARTIFACT} onClose={() => undefined} />);
    await screen.findByTestId("workbook-grid");

    // no SQL anywhere a person sees (owner 12-09): not in ··· More, not on the panel
    await user.click(screen.getByTestId("side-panel-more-btn"));
    expect(screen.getByTestId("side-panel-more-menu")).toBeInTheDocument();
    expect(screen.queryByTestId("side-panel-sql-btn")).toBeNull();
    expect(document.body).not.toHaveTextContent(/SELECT vendor|SQL/);
    await user.keyboard("{Escape}");

    // Open lightbox then unmount directly -> body overflow restored
    await user.click(screen.getByTestId("side-panel-expand"));
    expect(document.body.style.overflow).toBe("hidden");
    unmount();
    expect(document.body.style.overflow).toBe("");
  });

  it("shows a made workbook as its grid on the sheet the workbook opens on, with no Export Excel and revisions folded", async () => {
    const twoSheets: WorkbookGridData = {
      ...PREVIEW,
      active: 1,
      sheets: [PREVIEW.sheets[0], { ...PREVIEW.sheets[0], name: "AP Ledger Detail" }],
    };
    api.getWorkbookGrid.mockResolvedValue(twoSheets);
    const doc = DOC_ARTIFACT.documents![0];
    render(
      <AskSidePanelContent
        artifact={{ ...DOC_ARTIFACT, documents: [{ ...doc, changes: [{ field: "B2", before: "1", after: "2" }, { field: "B3", before: "3", after: "4" }] }] }}
        onClose={() => undefined}
      />,
    );
    await screen.findByTestId("workbook-grid");
    expect(api.getWorkbookGrid).toHaveBeenCalledWith("file:f_0123456789abcdef01234567", expect.anything());
    expect(screen.getByTestId("workbook-tab-1")).toHaveAttribute("aria-selected", "true");
    expect(screen.queryByRole("button", { name: /Export Excel/i })).toBeNull();
    const rev = screen.getByTestId("side-panel-revisions") as HTMLDetailsElement;
    expect(rev.open).toBe(false);
    expect(rev).toHaveTextContent("2 revisions");
  });
});
