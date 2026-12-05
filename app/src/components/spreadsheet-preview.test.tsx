import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { SpreadsheetPreviewData } from "@/lib/api";

const api = vi.hoisted(() => ({
  getSpreadsheetPreview: vi.fn(),
  getSharePointFolders: vi.fn(),
  uploadArtifactToSharePoint: vi.fn(),
  saveInsight: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import { AskSidePanelContent } from "./ask-side-panel";
import { SpreadsheetPreview } from "./spreadsheet-preview";

const SAMPLE_PREVIEW: SpreadsheetPreviewData = {
  name: "Vendor AP Ledger.xlsx",
  sheets: [
    {
      name: "AP Ledger",
      title: "Vendor AP Ledger 2025 to 2026",
      subtitle: "All amounts in USD.",
      headers: ["Document no.", "Date", "Amount", "Currency"],
      rows: [
        ["5099056", "2025-07-16", "2,775.00", "USD"],
        ["5101504", "2025-10-06", "2,902.65", "USD"],
        ["Total", "", "5,677.65", ""],
      ],
      total_rows: 3,
      truncated: false,
    },
    {
      name: "Freight Bills",
      title: "Freight Bills",
      subtitle: "",
      headers: ["Bill", "Amount"],
      rows: [
        ["1752", "650.00"],
        ["Total", "650.00"],
      ],
      total_rows: 2,
      truncated: false,
    },
  ],
};

describe("SpreadsheetPreview & AskSidePanelContent", () => {
  beforeEach(() => {
    api.getSpreadsheetPreview.mockReset().mockResolvedValue(SAMPLE_PREVIEW);
    api.getSharePointFolders.mockReset().mockResolvedValue({
      folders: [{ path: "Shared Documents/Finance", label: "Finance", file_count: 4 }],
    });
  });

  it("renders multi-tab spreadsheet preview with sheet switching, filtering, and SharePoint trigger", async () => {
    const onSave = vi.fn();
    render(
      <SpreadsheetPreview
        fileId="f_0123456789abcdef01234567"
        name="Vendor AP Ledger.xlsx"
        downloadUrl="/api/instruct/files/f_0123456789abcdef01234567"
        size={8192}
        onSaveToSharePoint={onSave}
      />,
    );

    expect(await screen.findByText("Vendor AP Ledger 2025 to 2026")).toBeInTheDocument();
    expect(screen.getByText("5,677.65")).toBeInTheDocument();
    expect(screen.getByTestId("spreadsheet-tab-0")).toHaveAttribute("aria-selected", "true");

    // Filter rows on Sheet 1
    await userEvent.type(screen.getByTestId("spreadsheet-filter-input"), "5101504");
    expect(screen.getByText("2,902.65")).toBeInTheDocument();
    expect(screen.queryByText("2,775.00")).toBeNull();

    // Switch to Sheet 2
    await userEvent.click(screen.getByTestId("spreadsheet-tab-1"));
    expect(screen.getByTestId("spreadsheet-tab-1")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText("1752")).toBeInTheDocument();

    // Save to SharePoint button fires callback
    await userEvent.click(screen.getByTestId("spreadsheet-save-sharepoint"));
    expect(onSave).toHaveBeenCalledTimes(1);
  });

  it("renders inline SpreadsheetPreview and Save to SharePoint inside AskSidePanelContent for xlsx documents", async () => {
    render(
      <AskSidePanelContent
        artifact={{
          id: "doc-1",
          kind: "document",
          title: "Vendor AP Ledger",
          subtitle: "Excel workbook",
          question: "Make an Excel workbook",
          documents: [
            {
              name: "Vendor AP Ledger.xlsx",
              kind: "xlsx",
              size: 8192,
              download_url: "/api/instruct/files/f_0123456789abcdef01234567",
            },
          ],
        }}
      />,
    );

    expect(await screen.findByTestId("spreadsheet-preview")).toBeInTheDocument();
    expect(await screen.findByText("5,677.65")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("spreadsheet-save-sharepoint"));
    await waitFor(() => expect(api.getSharePointFolders).toHaveBeenCalled());
    expect(await screen.findByTestId("sharepoint-upload-popover")).toBeInTheDocument();
  });

  it("resets stale preview on fileId change, links tabpanel aria-controls, detects Total in col 1, and preserves csv upload format", async () => {
    const csvPreview: SpreadsheetPreviewData = {
      name: "Export.csv",
      sheets: [
        {
          name: "Export",
          title: "Export Summary",
          subtitle: "",
          headers: ["Code", "Label", "Amount"],
          rows: [
            ["A1", "Row one", "10.00"],
            ["", "Total", "10.00"],
          ],
          total_rows: 2,
          truncated: false,
        },
      ],
    };
    let resolveSecond!: (v: SpreadsheetPreviewData) => void;
    api.getSpreadsheetPreview
      .mockResolvedValueOnce(SAMPLE_PREVIEW)
      .mockImplementationOnce(
        () =>
          new Promise<SpreadsheetPreviewData>((resolve) => {
            resolveSecond = resolve;
          }),
      );

    const { rerender } = render(
      <SpreadsheetPreview
        fileId="f_0123456789abcdef01234567"
        name="Vendor AP Ledger.xlsx"
        downloadUrl="/api/instruct/files/f_0123456789abcdef01234567"
        size={4096}
      />,
    );
    expect(await screen.findByText("Vendor AP Ledger 2025 to 2026")).toBeInTheDocument();
    const tab0 = screen.getByTestId("spreadsheet-tab-0");
    const panel = screen.getByRole("tabpanel");
    expect(tab0.getAttribute("aria-controls")).toBe(panel.id);
    expect(panel.getAttribute("aria-labelledby")).toBe(tab0.id);

    // Changing fileId immediately clears stale workbook rows while loading the new one
    rerender(
      <SpreadsheetPreview
        fileId="f_fedcba9876543210fedcba98"
        name="Export.csv"
        downloadUrl="/api/instruct/files/f_fedcba9876543210fedcba98"
        size={1024}
      />,
    );
    expect(screen.queryByText("Vendor AP Ledger 2025 to 2026")).toBeNull();
    resolveSecond(csvPreview);
    expect(await screen.findByText("Export Summary")).toBeInTheDocument();
    // Total row in column 1 (when column 0 is empty) receives bold total styling
    const totalCell = screen.getByText("Total");
    expect(totalCell.closest("tr")?.className).toContain("font-semibold");

    // AskSidePanelContent preserves .csv default format in SharePointUploadPopover
    api.getSpreadsheetPreview.mockResolvedValueOnce(csvPreview);
    render(
      <AskSidePanelContent
        artifact={{
          id: "doc-csv",
          kind: "document",
          title: "Export CSV",
          subtitle: "CSV",
          question: "Export CSV",
          documents: [
            {
              name: "Export.csv",
              kind: "csv",
              size: 1024,
              download_url: "/api/instruct/files/f_fedcba9876543210fedcba98",
            },
          ],
        }}
      />,
    );
    const saveButtons = await screen.findAllByTestId("spreadsheet-save-sharepoint");
    await userEvent.click(saveButtons[saveButtons.length - 1]);
    const popover = await screen.findByTestId("sharepoint-upload-popover");
    expect(popover).toBeInTheDocument();
    const csvBtn = screen.getByRole("button", { name: ".csv" });
    expect(csvBtn.className).toContain("liquid-glass-active");
  });

  it("renders horizontally scrollable 4+ bottom sheet tabs without clipping and hides redundant Export Excel for generated xlsx documents while keeping it for tables", async () => {
    const fourTabPreview: SpreadsheetPreviewData = {
      name: "Reconciliation.xlsx",
      sheets: [
        { name: "Summary", title: "Summary", subtitle: "", headers: ["Item", "Val"], rows: [["Total", "100"]], total_rows: 1, truncated: false },
        { name: "Vendor invoices", title: "Vendor invoices", subtitle: "", headers: ["Inv", "USD"], rows: [["5099056", "2775.00"]], total_rows: 1, truncated: false },
        { name: "Carrier freight", title: "Carrier freight", subtitle: "", headers: ["Bill", "CAD"], rows: [["1752", "650.00"]], total_rows: 1, truncated: false },
        { name: "Open points", title: "Open points", subtitle: "", headers: ["Point", "Owner"], rows: [["Confirm fee", "Ops"]], total_rows: 1, truncated: false },
      ],
    };
    api.getSpreadsheetPreview.mockResolvedValueOnce(fourTabPreview);

    const { unmount } = render(
      <AskSidePanelContent
        artifact={{
          id: "doc-xlsx-with-sql",
          kind: "document",
          title: "Vendor Reconciliation",
          subtitle: "Excel workbook",
          question: "Reconcile invoices",
          cited: [
            {
              about: "Vendor invoices",
              as_of: "2026-12-03",
              query: "SELECT inv, usd FROM ap",
              records: 1,
              columns: ["inv", "usd"],
              rows: [["5099056", "2775.00"]],
            },
          ],
          documents: [
            {
              name: "Reconciliation.xlsx",
              kind: "xlsx",
              size: 9216,
              download_url: "/api/instruct/files/f_0123456789abcdef01234567",
            },
          ],
        }}
      />,
    );

    expect(await screen.findByTestId("spreadsheet-preview")).toBeInTheDocument();
    const tablist = screen.getByTestId("spreadsheet-sheet-tabs");
    expect(tablist.className).toContain("overflow-x-auto");
    expect(tablist.className).toContain("flex-nowrap");
    for (let i = 0; i < 4; i++) {
      const tab = screen.getByTestId(`spreadsheet-tab-${i}`);
      expect(tab.className).toContain("shrink-0");
      expect(tab.className).toContain("whitespace-nowrap");
    }
    expect(screen.getByTestId("spreadsheet-tab-3")).toHaveTextContent("Open points");

    // Embedded SpreadsheetPreview suppresses its duplicate inner filename/size header
    expect(screen.queryByTestId("spreadsheet-preview-header")).toBeNull();
    expect(screen.getByTestId("spreadsheet-preview")).toHaveAttribute("data-embedded", "true");

    // Generated .xlsx artifact keeps Save to SharePoint + Download + Expand in header, hides redundant Export Excel,
    // and tucks Show SQL cleanly inside the ··· More menu (never staring at business users!)
    expect(screen.queryByTestId("side-panel-sql-btn")).toBeNull();
    expect(screen.getByTestId("spreadsheet-save-sharepoint")).toBeInTheDocument();
    expect(screen.getByTestId("spreadsheet-download")).toBeInTheDocument();
    expect(screen.getByTestId("side-panel-expand")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Export Excel/i })).toBeNull();

    // Show SQL is 1 click away inside ··· More
    await userEvent.click(screen.getByTestId("side-panel-more-btn"));
    expect(screen.getByTestId("side-panel-sql-btn")).toBeInTheDocument();
    await userEvent.click(screen.getByTestId("side-panel-sql-btn"));
    expect(screen.getByTestId("side-panel-sql")).toHaveTextContent("SELECT inv, usd FROM ap");

    // Expand opens the 90vw full-screen lightbox modal and closes cleanly on Escape
    await userEvent.click(screen.getByTestId("side-panel-expand"));
    expect(screen.getByTestId("side-panel-lightbox")).toBeInTheDocument();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByTestId("side-panel-lightbox")).toBeNull();
    unmount();

    // Non-document SQL/Markdown table artifact STILL exposes Export Excel inside the ··· More menu
    render(
      <AskSidePanelContent
        artifact={{
          id: "tbl-1",
          kind: "table",
          title: "Open POs",
          subtitle: "2 rows",
          question: "Show open POs",
          table: {
            head: ["PO number", "Amount"],
            rows: [
              ["PO1001", "500.00"],
              ["PO1002", "750.00"],
            ],
            sql: "SELECT po_number, amount FROM pos",
          },
        }}
      />,
    );
    await userEvent.click(await screen.findByTestId("side-panel-more-btn"));
    expect(await screen.findByRole("button", { name: /Export Excel/i })).toBeInTheDocument();
  });

  it("defaults to the first multi-row data sheet instead of a 1-row Summary cover tab and collapses revisions by default", async () => {
    const coverThenData: SpreadsheetPreviewData = {
      name: "Reconciliation.xlsx",
      sheets: [
        { name: "Summary", title: "Summary", subtitle: "", headers: ["Note", "Value"], rows: [["Prepared", "Today"]], total_rows: 1, truncated: false },
        {
          name: "AP Ledger",
          title: "AP Ledger Detail",
          subtitle: "",
          headers: ["Doc", "Amount"],
          rows: [
            ["5099056", "2,775.00"],
            ["5101504", "2,902.65"],
            ["Total", "5,677.65"],
          ],
          total_rows: 3,
          truncated: false,
        },
      ],
    };
    api.getSpreadsheetPreview.mockResolvedValueOnce(coverThenData);
    render(
      <AskSidePanelContent
        artifact={{
          id: "doc-revs",
          kind: "document",
          title: "Reconciliation.xlsx",
          subtitle: "Excel workbook",
          question: "Build workbook",
          documents: [
            {
              name: "Reconciliation.xlsx",
              kind: "xlsx",
              size: 8192,
              download_url: "/api/instruct/files/f_0123456789abcdef01234567",
              changes: [
                { field: "Currency", before: "CAD", after: "USD" },
                { field: "Total", before: "5,000.00", after: "5,677.65" },
              ],
            },
          ],
        }}
      />,
    );

    expect(await screen.findByText("AP Ledger Detail")).toBeInTheDocument();
    expect(screen.getByTestId("spreadsheet-tab-1")).toHaveAttribute("aria-selected", "true");
    expect(screen.getByTestId("spreadsheet-tab-0")).toHaveAttribute("aria-selected", "false");
    const revDetails = screen.getByTestId("side-panel-revisions") as HTMLDetailsElement;
    expect(revDetails.open).toBe(false);
    expect(revDetails).toHaveTextContent("2 revisions");
  });

  it("shows a document sheet (Read Me) as text blocks, not a table with a guessed header", async () => {
    const data: SpreadsheetPreviewData = {
      name: "PO.xlsx",
      sheets: [
        {
          name: "Read Me", kind: "document", title: "", subtitle: "", headers: [],
          blocks: [
            { type: "title", text: "PO4344 lines" },
            { type: "heading", text: "Contents" },
            { type: "fields", cells: ["PO header total", "3,135.75", "USD"] },
            { type: "text", text: "Where the numbers come from: the Sources tab." },
          ],
          rows: [["PO4344 lines"], ["Contents"], ["PO header total", "3,135.75", "USD"], ["Where"]],
          total_rows: 4, truncated: false,
        },
      ],
    };
    api.getSpreadsheetPreview.mockResolvedValue(data);
    render(<SpreadsheetPreview fileId="f1" name="PO.xlsx" downloadUrl="/d" />);
    const doc = await screen.findByTestId("spreadsheet-document");
    expect(doc).toHaveTextContent("PO4344 lines");
    expect(doc).toHaveTextContent("PO header total");
    expect(doc).toHaveTextContent("3,135.75");
    expect(screen.queryByRole("columnheader")).toBeNull();
  });

  it("puts a Total label left-aligned across the leading id columns, whatever the column types", async () => {
    const data: SpreadsheetPreviewData = {
      name: "AP.xlsx",
      sheets: [{
        name: "Invoices", title: "", subtitle: "", headers: ["Doc", "Invoice", "Date", "Amount"],
        rows: [["5099056", "5099056", "16 Jul 2025", "2,775.00"], ["5101504", "5101504", "6 Oct 2025", "100.00"],
               ["Total", "", "", "2,875.00"]],
        total_rows: 3, truncated: false,
      }],
    };
    api.getSpreadsheetPreview.mockResolvedValue(data);
    render(<SpreadsheetPreview fileId="f2" name="AP.xlsx" downloadUrl="/d" />);
    const label = await screen.findByText("Total");
    expect(label.tagName).toBe("TD");
    expect(label).toHaveAttribute("colspan", "3");
    expect(label.className).toContain("text-left");
    expect(screen.getByText("2,875.00")).toBeInTheDocument();
  });
});
