import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SpreadsheetPreviewData } from "@/lib/api";

const api = vi.hoisted(() => ({
  getSpreadsheetPreview: vi.fn(),
  getSharePointFolders: vi.fn(),
  uploadArtifactToSharePoint: vi.fn(),
  saveInsight: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));

import type { CanvasArtifact } from "./ask-answer-helpers";
import { AskSidePanelContent } from "./ask-side-panel";

const PREVIEW: SpreadsheetPreviewData = {
  name: "Robertet Sage AP and Stork Freight - Sidia fragrance 2025-2026.xlsx",
  sheets: [
    {
      name: "Summary",
      title: "Summary",
      subtitle: "",
      headers: ["Vendor", "Amount"],
      rows: [["Robertet", "5677.65"]],
      total_rows: 1,
      truncated: false,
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
    api.getSpreadsheetPreview.mockReset().mockResolvedValue(PREVIEW);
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
    await screen.findByTestId("spreadsheet-preview");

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
    await screen.findByTestId("spreadsheet-preview");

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

  it("restores body scroll cleanly if unmounted while expanded and swallows SQL clipboard rejection", async () => {
    const user = userEvent.setup();
    const writeText = vi.fn().mockRejectedValue(new Error("Clipboard denied"));
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });

    const { unmount } = render(<AskSidePanelContent artifact={DOC_ARTIFACT} onClose={() => undefined} />);
    await screen.findByTestId("spreadsheet-preview");

    // Nit 1: rejected clipboard write does not throw unhandled rejection
    await user.click(screen.getByTestId("side-panel-more-btn"));
    await user.click(screen.getByTestId("side-panel-sql-btn"));
    await user.click(screen.getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledTimes(1);

    // Open lightbox then unmount directly -> body overflow restored
    await user.click(screen.getByTestId("side-panel-expand"));
    expect(document.body.style.overflow).toBe("hidden");
    unmount();
    expect(document.body.style.overflow).toBe("");
  });
});
