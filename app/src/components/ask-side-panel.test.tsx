import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { WorkbookGridData } from "@/lib/api";

const api = vi.hoisted(() => ({
  getWorkbookGrid: vi.fn(),
  getSharePointFolders: vi.fn(),
  uploadArtifactToSharePoint: vi.fn(),
  saveInsight: vi.fn(),
  fetchApiFile: vi.fn(),
  keepLayout: vi.fn(),
}));
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));
vi.mock("./sheet-editor/sheet-editor", () => ({
  SheetEditor: ({ handle, name }: { handle: string; name: string }) => <div data-testid="sheet-editor-stub">{`${handle}|${name}`}</div>,
}));

import type { CanvasArtifact } from "./ask-answer-helpers";
import { AskSidePanelContent } from "./ask-side-panel";

/** Whether the page under a modal is kept from scrolling (Radix's scroll lock marks <body>). */
function scrollLocked(): boolean {
  return document.body.hasAttribute("data-scroll-locked") || document.body.style.overflow === "hidden";
}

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

// The panel's SharePoint save dialog and Excel export are lazy modules (loaded on first use).
// Their import and transform is load time, not the panel's behaviour: on a loaded runner the first
// test to open the save dialog spent its whole 10 s on it (12-17). Loaded once here.
beforeAll(async () => {
  await Promise.all([import("@/components/artifacts/sharepoint-upload-popover"), import("@/components/excel-export-button")]);
});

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

  // F2 (12-15 walk): a made workbook had a read-only viewer when made, an editable grid in the
  // chat column after a reload and a full page from its card. One place to view it (this
  // panel), one obvious Edit that opens the editor with room to work, the viewer again after.
  it("offers one Edit for a made workbook: the editor opens expanded, and closing it returns to the viewer", async () => {
    const user = userEvent.setup();
    render(<AskSidePanelContent artifact={DOC_ARTIFACT} onClose={() => undefined} />);
    await screen.findByTestId("workbook-grid");
    expect(screen.queryByTestId("sheet-editor-stub")).toBeNull();
    await user.click(screen.getByTestId("side-panel-edit"));
    const lightbox = await screen.findByTestId("side-panel-lightbox");
    expect(within(lightbox).getByTestId("sheet-editor-stub")).toHaveTextContent("file:f_0123456789abcdef01234567|");
    expect(within(lightbox).queryByTestId("side-panel-edit")).toBeNull();
    // the editor carries its own Download: the header's is not drawn beside it (one, not two)
    expect(within(lightbox).queryByTestId("spreadsheet-download")).toBeNull();
    await user.click(within(lightbox).getByTestId("close-side-panel"));
    await waitFor(() => expect(screen.queryByTestId("side-panel-lightbox")).toBeNull());
    expect(screen.queryByTestId("sheet-editor-stub")).toBeNull();
    // Expand alone shows the viewer, not the editor
    await user.click(screen.getByTestId("side-panel-expand"));
    const again = await screen.findByTestId("side-panel-lightbox");
    expect(within(again).queryByTestId("sheet-editor-stub")).toBeNull();
    expect(within(again).getByTestId("spreadsheet-download")).toBeInTheDocument();   // the viewer keeps its Download
  });

  it("has Edit for every kind an editor opens (a workbook, a document, a deck, a PDF, text) and none for a CSV", async () => {
    for (const [name, kind, edits] of [["export.csv", "csv", false], ["Memo.docx", "docx", true], ["Deck.pptx", "pptx", true],
      ["COA.pdf", "pdf", true], ["Notes.md", "md", true]] as const) {
      const { unmount } = render(<AskSidePanelContent artifact={{ ...DOC_ARTIFACT, id: name, title: name,
        documents: [{ name, kind, size: 10, download_url: "/api/instruct/files/f_0123456789abcdef01234567" }] }} />);
      if (edits) expect(screen.getByTestId("side-panel-edit")).toBeInTheDocument();
      else expect(screen.queryByTestId("side-panel-edit")).toBeNull();
      unmount();
    }
  });

  it("moves focus into the expanded lightbox, locks body scroll, restores focus + scroll on close, and keeps nested Escape scoped to inner menus/popovers", async () => {
    const user = userEvent.setup();
    render(<AskSidePanelContent artifact={DOC_ARTIFACT} onClose={() => undefined} />);
    await screen.findByTestId("workbook-grid");

    const expandBtn = screen.getByTestId("side-panel-expand");
    await user.click(expandBtn);

    const lightbox = await screen.findByTestId("side-panel-lightbox");
    // the dialog locks scroll and moves focus in its own effects after it mounts: waited for, not
    // assumed at the instant it shows (12-17: a loaded runner checked before they ran)
    await waitFor(() => expect(scrollLocked()).toBe(true));
    await waitFor(() => expect(lightbox.contains(document.activeElement)).toBe(true));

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
    await waitFor(() => expect(scrollLocked()).toBe(false));
    await waitFor(() => expect(document.activeElement).toBe(expandBtn));
  });

  it("keeps a made file as the layout to follow from now on, by the kind the person names", async () => {
    const user = userEvent.setup();
    api.keepLayout.mockReset().mockResolvedValue({ kept: true, kind: "customer quotes", name: "x.xlsx" });
    render(<AskSidePanelContent artifact={DOC_ARTIFACT} onClose={() => undefined} />);
    await screen.findByTestId("workbook-grid");
    await user.click(screen.getByTestId("side-panel-more-btn"));
    const form = screen.getByTestId("side-panel-keep-layout");
    expect(within(form).getByRole("button", { name: "Mine" })).toBeDisabled();
    await user.type(within(form).getByLabelText("Use this layout from now on for"), "customer quotes");
    await user.click(within(form).getByRole("button", { name: "Mine" }));
    expect(api.keepLayout).toHaveBeenCalledWith("customer quotes", "file:f_0123456789abcdef01234567", "me", false);
    expect(await within(form).findByRole("status")).toHaveTextContent("Your customer quotes now follow this layout.");
    // the company's default: nothing is kept until the owner's second step
    api.keepLayout.mockClear();
    await user.click(within(form).getByRole("button", { name: "Company default" }));
    expect(api.keepLayout).not.toHaveBeenCalled();
    const ask = within(form).getByTestId("side-panel-company-confirm");
    expect(ask).toHaveTextContent("Everyone who makes customer quotes will open this file");
    await user.click(within(ask).getByRole("button", { name: "Confirm" }));
    expect(api.keepLayout).toHaveBeenCalledWith("customer quotes", "file:f_0123456789abcdef01234567", "company", true);
  });

  it("expanded from inside another modal (the library's viewer), it is that modal's top layer: it takes the pointer, and Esc or X closes only it", async () => {
    // 12-15 live: a bare portal under <body> inherited the outer dialog's pointer-events:
    // none, so the expanded page could not scroll and its X could not be clicked
    const user = userEvent.setup();
    const { Sheet } = await import("@/components/ui/sheet");
    render(
      <Sheet open onOpenChange={() => undefined} title="Viewer">
        <AskSidePanelContent artifact={DOC_ARTIFACT} />
      </Sheet>,
    );
    await screen.findByTestId("workbook-grid");
    await user.click(screen.getByTestId("side-panel-expand"));
    const lightbox = await screen.findByTestId("side-panel-lightbox");
    expect(document.body.style.pointerEvents).toBe("none");          // the outer modal's rule
    expect(lightbox.style.pointerEvents).toBe("auto");               // this layer takes the pointer
    await user.click(within(lightbox).getByTestId("close-side-panel"));
    await waitFor(() => expect(screen.queryByTestId("side-panel-lightbox")).toBeNull());
    expect(screen.getByTestId("evidence-drawer")).toBeInTheDocument(); // the viewer stays open
    await user.click(screen.getByTestId("side-panel-expand"));
    await screen.findByTestId("side-panel-lightbox");
    await user.keyboard("{Escape}");
    await waitFor(() => expect(screen.queryByTestId("side-panel-lightbox")).toBeNull());
    expect(screen.getByTestId("evidence-drawer")).toBeInTheDocument();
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

    // Open lightbox then unmount directly -> body scroll restored
    await user.click(screen.getByTestId("side-panel-expand"));
    await screen.findByTestId("side-panel-lightbox");
    expect(scrollLocked()).toBe(true);
    unmount();
    await waitFor(() => expect(scrollLocked()).toBe(false));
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

  it("runs an interactive page in a frame with no same-origin access, and lists the chat's other files", async () => {
    const url = "/api/instruct/files/f_000000000000000000000009";
    const page: CanvasArtifact = { id: "doc:p", kind: "document", title: "Dashboard.html", subtitle: "", question: "q",
      documents: [{ name: "Dashboard.html", kind: "html", size: 9000, download_url: url, artifact_url: `${url}/artifact.html` }] };
    const files = [
      { id: url, name: "Dashboard.html", kind: "html", size: 9000, downloadUrl: url, date: "2026-12-14" },
      { id: "/api/instruct/files/f_000000000000000000000008", name: "Revenue.xlsx", kind: "xlsx", size: 9000, downloadUrl: "/api/instruct/files/f_000000000000000000000008", date: "2026-12-14" },
    ];
    const opened: CanvasArtifact[] = [];
    // the frame's own request carries no sign-in header (Microsoft sign-in is a bearer token
    // only, 12-15): the page is framed through a one-time view the app's signed-in read mints
    const view = `${url}/artifact.html?view=${"A".repeat(43)}`;
    api.fetchApiFile.mockImplementation(async () => new Response(JSON.stringify({ url: view })));
    render(<AskSidePanelContent artifact={page} threadFiles={files} onOpenFile={(a) => opened.push(a)} />);
    const frame = (await screen.findByTestId("side-panel-artifact")) as HTMLIFrameElement;
    expect(api.fetchApiFile).toHaveBeenCalledWith(`${url}/artifact-view`, expect.anything());
    expect(frame.getAttribute("src")).toBe(view);
    expect(frame.getAttribute("sandbox")).toBe("allow-scripts");
    // it fills the viewer: in a block of set height (the reader, the phone sheet) the panel
    // takes its whole height, or the frame keeps a browser's default 150 px (live 12-15)
    expect(screen.getByTestId("side-panel-root")).toHaveClass("h-full");
    // its first load is shown; a second (the page navigated itself) blanks it
    frame.dispatchEvent(new Event("load"));
    expect(screen.getByTestId("side-panel-artifact")).toBeTruthy();
    frame.dispatchEvent(new Event("load"));
    expect(await screen.findByTestId("side-panel-artifact-left")).toBeTruthy();
    cleanup();
    // a view answer naming any other address is never framed; a refused view says why, with Try again
    api.fetchApiFile.mockResolvedValueOnce(new Response(JSON.stringify({ url: "https://example.com/x.html" })));
    render(<AskSidePanelContent artifact={page} />);
    expect(await screen.findByTestId("side-panel-artifact-failed")).toHaveTextContent("did not name this page");
    expect(screen.queryByTestId("side-panel-artifact")).toBeNull();
    cleanup();
    const { ApiError } = await import("@/lib/errors");
    api.fetchApiFile.mockRejectedValueOnce(new ApiError(404, "not_found"));
    render(<AskSidePanelContent artifact={page} />);
    const failed = await screen.findByTestId("side-panel-artifact-failed");
    expect(failed).toHaveTextContent("The page did not open");
    await userEvent.click(within(failed).getByRole("button", { name: "Try again" }));
    expect((await screen.findByTestId("side-panel-artifact")).getAttribute("src")).toBe(view);
    cleanup();
    render(<AskSidePanelContent artifact={page} threadFiles={files} onOpenFile={(a) => opened.push(a)} />);
    const list = screen.getByTestId("thread-files");
    expect(list).toHaveTextContent("2 files in this chat");
    await userEvent.click(within(list).getByText("Revenue.xlsx"));
    expect(opened[0].documents?.[0].name).toBe("Revenue.xlsx");
  });

  it("shows a page's versions as one file: the latest framed, an earlier one a click away", async () => {
    const v1 = "/api/instruct/files/f_000000000000000000000001";
    const v2 = "/api/instruct/files/f_000000000000000000000002";
    const page: CanvasArtifact = { id: `doc:${v2}`, kind: "document", title: "Growth.html", subtitle: "", question: "q",
      documents: [{ name: "Growth.html", kind: "html", size: 9000, download_url: v2, artifact_url: `${v2}/artifact.html`,
        versions: [{ download_url: v1, artifact_url: `${v1}/artifact.html`, name: "growth_draft.html", size: 8000 }] }] };
    api.fetchApiFile.mockImplementation(async (path: string) =>
      new Response(JSON.stringify({ url: `${path.replace("/artifact-view", "/artifact.html")}?view=${"A".repeat(43)}` })));
    render(<AskSidePanelContent artifact={page} />);
    const versions = screen.getByTestId("file-versions");
    expect(within(versions).getByRole("button", { name: "2" })).toHaveAttribute("aria-current", "true");
    expect((await screen.findByTestId("side-panel-artifact")).getAttribute("src")).toContain(`${v2}/artifact.html`);
    await userEvent.click(within(versions).getByRole("button", { name: "1" }));
    await waitFor(() => expect(screen.getByTestId("side-panel-artifact").getAttribute("src")).toContain(`${v1}/artifact.html`));
    expect(versions).toHaveTextContent("an earlier version");
    expect(screen.getByTestId("spreadsheet-download")).toHaveAttribute("href", v1);
  });

  it("never frames an address that is not the made page's own route", () => {
    const url = "/api/instruct/files/f_000000000000000000000009";
    const page: CanvasArtifact = { id: "doc:x", kind: "document", title: "x.html", subtitle: "", question: "q",
      documents: [{ name: "x.html", kind: "html", size: 9, download_url: url, artifact_url: "https://example.com/x.html" }] };
    render(<AskSidePanelContent artifact={page} />);
    expect(screen.queryByTestId("side-panel-artifact")).toBeNull();
  });
});
