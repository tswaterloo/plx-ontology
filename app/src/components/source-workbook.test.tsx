import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "@/lib/errors";
import type { WorkbookGridData } from "@/lib/api";

const api = vi.hoisted(() => ({
  getSource: vi.fn(), fileOriginal: vi.fn(),
  getWorkbookGrid: vi.fn(), getFilePages: vi.fn(), filePageImage: vi.fn(),
}));
const handle = "graph-mail://box/m1@v1#attachment=sheet";
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<object>()), ...api }));
// the editable grid stands in by what it was asked to open (its own tests drive the grid)
vi.mock("@/components/sheet-editor/sheet-editor", () => ({
  SheetEditor: ({ handle: h, name }: { handle: string; name: string }) => <div data-testid="sheet-editor" data-handle={h}>{name}</div>,
}));

import { AnswerContextPanel } from "./answer-context";
import { AskReader } from "./ask-reader";
import { FileViewer } from "./files";


const source = { handle, title: "Stock.xlsx", label: "Attachment", system: "Email", kind: "text", text: "Captured cells", fields: {} };

describe("Source workbook", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    vi.stubGlobal("URL", class extends URL {
      static createObjectURL() { return "blob:https://example.org/sheet"; }
      static revokeObjectURL() {}
    });
    api.getSource.mockResolvedValue(source);
    api.fileOriginal.mockResolvedValue(new Blob(["sheet"]));
    api.getWorkbookGrid.mockResolvedValue({
      handle, name: source.title, active: 0, font: {}, styles: [{}],
      sheets: [{ name: "Stock", hidden: false, cells: [[0, 0, "Cartons", 0, "s"]], cols: [], rows: [],
        merges: [], freeze: { rows: 0, cols: 0 }, charts: [], pictures: [], notes: ["Sheet note"],
        gridlines: true, default_col_px: 80, default_row_px: 20, max_row: 1, max_col: 1 }],
    } satisfies WorkbookGridData);
  });
  afterEach(() => vi.unstubAllGlobals());

  function openFileCitation(original = "held") {
    render(
      <AskReader onReturn={vi.fn()}>
        <AnswerContextPanel openKey="file" ctx={{
          answer: {
            answer_id: "a1", conversation_id: "c1", question: "Which file?", outcome: "answered",
            access_label: null, latency_ms: 5, direct_answer: "Stock", facts: [], not_found: [], hidden: { count: 0 },
            conflicts: [], freshness: { as_of: "2026-12-01" }, cited: [],
          },
          sources: [{ handle, title: source.title, kind: "File", system: "File", opened: true,
            open_url: "/source?" + new URLSearchParams({ handle, original }) }],
          steps: [], stepOf: new Map(), view: { k: "source", n: 1 },
        }} />
      </AskReader>,
    );
  }

  it("requests a workbook only on demand and keeps captured text when the preview closes", async () => {
    const user = userEvent.setup();
    openFileCitation();
    const preview = await screen.findByRole("button", { name: "Preview file" });
    expect(api.fileOriginal).not.toHaveBeenCalled();
    expect(api.getWorkbookGrid).not.toHaveBeenCalled();
    expect(screen.getByText("Text from the file").closest("details")).not.toHaveAttribute("open");
    expect(screen.getByTestId("answer-source-view").firstElementChild).toBe(screen.getByTestId("answer-source-custody"));
    await user.click(preview);
    await screen.findByTestId("workbook-grid-table");
    expect(preview).toHaveAttribute("aria-expanded", "true");
    const captured = screen.getByText("Text from the file").closest("details");
    expect(captured).not.toHaveAttribute("open");
    await user.click(screen.getByText("Text from the file"));
    expect(captured).toHaveAttribute("open");
    await user.click(preview);
    expect(screen.queryByTestId("workbook-grid-table")).toBeNull();
    expect(screen.getByText(/Captured cells/)).toBeInTheDocument();
  });

  it.each([["text_only", {}], ["held", { can_open: "false" }]] as const)(
    "keeps a restricted citation text-only with a %s URL hint", async (original, fields) => {
      api.getSource.mockResolvedValue({ ...source, fields });
      openFileCitation(original);
      expect(await screen.findByText(/Captured cells/)).toBeVisible();
      expect(screen.queryByText("Text from the file")).toBeNull();
      expect(screen.queryByRole("button", { name: "Preview file" })).toBeNull();
      expect(screen.queryByTestId("edit-sheet-original")).toBeNull();
      expect(api.fileOriginal).not.toHaveBeenCalled();
      expect(api.getWorkbookGrid).not.toHaveBeenCalled();
    },
  );

  it("offers an opened workbook for editing in place, and goes back to the file as it is", async () => {
    const user = userEvent.setup();
    openFileCitation();
    await user.click(await screen.findByRole("button", { name: "Preview file" }));
    await screen.findByTestId("workbook-grid-table");
    expect(screen.queryByTestId("sheet-editor")).toBeNull();
    await user.click(screen.getByTestId("edit-sheet-original"));
    expect(screen.getByTestId("sheet-editor")).toHaveAttribute("data-handle", handle);
    expect(screen.queryByTestId("workbook-grid-table")).toBeNull();
    await user.click(screen.getByTestId("edit-sheet-original"));
    expect(await screen.findByTestId("workbook-grid-table")).toHaveTextContent("Cartons");
    expect(screen.queryByTestId("sheet-editor")).toBeNull();
  });

  it("offers no editing for a workbook kind the grid does not save (csv)", async () => {
    api.getSource.mockResolvedValue({ ...source, title: "Stock.csv" });
    openFileCitation();
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));
    await screen.findByTestId("workbook-grid-table");
    expect(screen.queryByTestId("edit-sheet-original")).toBeNull();
  });

  it.each(["xlsx", "XLSM", "csv"])("opens an accessible %s with its download, notes and Print view", async (ext) => {
    const title = "Stock." + ext;
    api.getSource.mockResolvedValue({ ...source, title });
    api.getFilePages.mockResolvedValue({ handle, name: title, pages: 1, width_pt: 612, height_pt: 792 });
    api.filePageImage.mockResolvedValue(new Blob(["png"]));
    openFileCitation();
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));
    expect(await screen.findByTestId("workbook-grid-table")).toHaveTextContent("Cartons");
    expect(api.getWorkbookGrid.mock.calls[0][0]).toBe(handle);
    expect(screen.getByTestId("file-download")).toHaveAttribute("download", title);
    expect(screen.getByTestId("workbook-notes")).toHaveTextContent("Sheet note");
    expect(screen.queryByText(/Download it to open it/)).toBeNull();
    await userEvent.click(screen.getByRole("tab", { name: "Print view" }));
    expect(await screen.findByTestId("file-page")).toBeInTheDocument();
    expect(api.getFilePages.mock.calls[0][0]).toBe(handle);
    expect(screen.getByTestId("file-download")).toBeInTheDocument();
    expect(screen.getByTestId("answer-source-custody")).toHaveTextContent("Outlook");
  });

  it.each([{ original: "text_only" }, { can_open: "false" }])("waits for source restrictions over the URL hint %o", async (fields) => {
    let finish!: () => void;
    api.getSource.mockReturnValue(new Promise((resolve) => { finish = () => resolve({ ...source, fields }); }));
    openFileCitation();
    expect(screen.queryByRole("button", { name: "Preview file" })).toBeNull();
    await act(async () => { finish(); });
    expect(await screen.findByText(/Captured cells/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Preview file" })).toBeNull();
    expect(api.fileOriginal).not.toHaveBeenCalled();
    expect(api.getWorkbookGrid).not.toHaveBeenCalled();
  });

  it("does not preview another attachment's metadata", async () => {
    api.getSource.mockResolvedValue({ ...source, handle: "sharepoint://demo/other" });
    openFileCitation();
    await screen.findByTestId("answer-source-view");
    expect(screen.queryByRole("button", { name: "Preview file" })).toBeNull();
    expect(api.fileOriginal).not.toHaveBeenCalled();
  });

  it("opens office document pages after the matching source arrives", async () => {
    const title = "Notes.docx";
    let finish!: () => void;
    api.getSource.mockReturnValue(new Promise((resolve) => { finish = () => resolve({ ...source, title }); }));
    api.getFilePages.mockResolvedValue({ handle, name: title, pages: 1, width_pt: 612, height_pt: 792 });
    api.filePageImage.mockResolvedValue(new Blob(["png"]));
    openFileCitation();
    expect(api.fileOriginal).not.toHaveBeenCalled();
    expect(api.getFilePages).not.toHaveBeenCalled();
    await act(async () => { finish(); });
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));
    await screen.findByTestId("file-page");
    expect(api.getFilePages.mock.calls[0][0]).toBe(handle);
    expect(screen.getByTestId("file-download")).toHaveAttribute("download", title);
    expect(api.getWorkbookGrid).not.toHaveBeenCalled();
  });

  it("fits the original PDF to the Ask reader, keeping the original download untouched", async () => {
    api.getSource.mockResolvedValueOnce({ ...source, title: "Receipt.pdf" });
    api.fileOriginal.mockResolvedValueOnce(new Blob(["sample"], { type: "application/pdf" }));
    openFileCitation();
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));
    const frame = await screen.findByTestId("file-pdf");
    expect(frame).toHaveAttribute("src", "blob:https://example.org/sheet#navpanes=0&view=FitH");
    expect(screen.getByTestId("file-download")).toHaveAttribute("href", "blob:https://example.org/sheet");
    expect(api.fileOriginal).toHaveBeenCalledTimes(1);
    expect(api.getFilePages).not.toHaveBeenCalled();
    expect(api.filePageImage).not.toHaveBeenCalled();
  });

  it("leaves the standalone PDF viewer at its native default", async () => {
    api.fileOriginal.mockResolvedValueOnce(new Blob(["sample"], { type: "application/pdf" }));
    render(<FileViewer handle={handle} name="Receipt.pdf" />);
    expect(await screen.findByTestId("file-pdf")).toHaveAttribute("src", "blob:https://example.org/sheet");
  });

  it.each(["application/pdf", "image/png", "application/octet-stream"])(
    "keeps a zero-byte %s original downloadable without mounting a standalone preview", async (type) => {
      api.fileOriginal.mockResolvedValue(new Blob([], { type }));
      render(<FileViewer handle="sharepoint://drive/item@v1" name="Sample.pdf"
        original="unknown" preview={<span>Alternate preview</span>} />);
      expect(await screen.findByTestId("file-empty")).toHaveTextContent("The original file is empty (0 bytes).");
      expect(screen.getByTestId("file-download")).toHaveAttribute("download", "Sample.pdf");
      expect(screen.queryByText("Open in a new tab")).toBeNull();
      expect(screen.queryByText("Alternate preview")).toBeNull();
      expect(screen.queryByText(/Opening the file/)).toBeNull();
      expect(screen.queryByTestId("file-pdf")).toBeNull();
      expect(screen.queryByTestId("file-image")).toBeNull();
    },
  );

  it("ignores a late empty download from the last file and revokes the current URL once", async () => {
    let finish!: (blob: Blob) => void;
    const late = new Promise<Blob>((resolve) => { finish = resolve; });
    const create = vi.spyOn(URL, "createObjectURL");
    const revoke = vi.spyOn(URL, "revokeObjectURL");
    api.fileOriginal.mockResolvedValue(new Blob(["data"], { type: "application/pdf" }))
      .mockReturnValueOnce(late);
    const view = render(<FileViewer handle="sharepoint://drive/one@v1" name="First.pdf" />);
    const signal: AbortSignal = api.fileOriginal.mock.calls[0][1];
    view.rerender(<FileViewer handle="sharepoint://drive/two@v1" name="Second.pdf" />);
    expect(signal.aborted).toBe(true);
    expect(await screen.findByTestId("file-pdf")).toBeVisible();
    await act(async () => { finish(new Blob([])); await late; });
    expect(screen.queryByTestId("file-empty")).toBeNull();
    expect(screen.getByTestId("file-download")).toHaveAttribute("download", "Second.pdf");
    expect(create).toHaveBeenCalledTimes(1);
    expect(revoke).not.toHaveBeenCalled();
    view.unmount();
    expect(revoke).toHaveBeenCalledTimes(1);
    expect(revoke).toHaveBeenCalledWith("blob:https://example.org/sheet");
  });

  it("checks empty originals only on demand in Ask and leaves extracted text available", async () => {
    api.fileOriginal.mockResolvedValue(new Blob([]));
    openFileCitation();
    const button = await screen.findByRole("button", { name: "Preview file" });
    expect(api.fileOriginal).not.toHaveBeenCalled();
    expect(screen.queryByTestId("file-empty")).toBeNull();
    await userEvent.click(button);
    expect(await screen.findByTestId("file-empty")).toBeVisible();
    expect(screen.getByTestId("file-download")).toHaveAttribute("download", source.title);
    expect(api.getWorkbookGrid).not.toHaveBeenCalled();
    expect(api.getFilePages).not.toHaveBeenCalled();
    await userEvent.click(screen.getByText("Text from the file"));
    expect(screen.getByText(/Captured cells/)).toBeVisible();
  });

  it("does not mistake a text-only response for an empty original", async () => {
    api.fileOriginal.mockRejectedValue(new ApiError(410, "original_not_held"));
    render(<FileViewer handle="sharepoint://drive/item@v1" name="Sample.pdf" />);
    expect(await screen.findByTestId("file-text-only")).toBeVisible();
    expect(screen.queryByTestId("file-empty")).toBeNull();
    expect(screen.queryByTestId("file-download")).toBeNull();
  });

  it.each([["application/pdf", "file-pdf"], ["image/png", "file-image"]])("keeps the native %s preview", async (type, testId) => {
    api.fileOriginal.mockResolvedValue(new Blob(["demo"], { type }));
    openFileCitation();
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));
    await screen.findByTestId(testId);
    expect(api.getFilePages).not.toHaveBeenCalled();
    expect(api.getWorkbookGrid).not.toHaveBeenCalled();
  });

  it("retains the download and text if office page rendering fails", async () => {
    api.getSource.mockResolvedValue({ ...source, title: "Notes.doc" });
    api.getFilePages.mockRejectedValue(new ApiError(422, "unsupported"));
    openFileCitation();
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));
    await screen.findByTestId("page-viewer-error");
    expect(screen.getByTestId("file-download")).toHaveAttribute("download", "Notes.doc");
    expect(screen.getByText(/Captured cells/)).toBeInTheDocument();
  });

  it("does not request previews when the original cannot open", async () => {
    api.fileOriginal.mockRejectedValue(new ApiError(403, "forbidden"));
    openFileCitation();
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));

    expect(await screen.findByTestId("file-gone")).toBeInTheDocument();
    expect(api.getWorkbookGrid).not.toHaveBeenCalled();
  });

  it("retains the download and source text when the grid fails", async () => {
    api.getWorkbookGrid.mockRejectedValue(new ApiError(422, "unsupported"));
    openFileCitation();
    await userEvent.click(await screen.findByRole("button", { name: "Preview file" }));
    await screen.findByTestId("workbook-grid-error");
    expect(screen.getByTestId("file-download")).toBeInTheDocument();
    expect(screen.getByText(/Captured cells/)).toBeInTheDocument();
  });
});
