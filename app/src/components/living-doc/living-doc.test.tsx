import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { LivingDocData } from "@/lib/api-living-docs";

const api = vi.hoisted(() => ({
  openDoc: vi.fn(),
  getDoc: vi.fn(),
  saveDoc: vi.fn(),
  getVersion: vi.fn(),
  restoreVersion: vi.fn(),
  addComment: vi.fn(),
  replyComment: vi.fn(),
  resolveComment: vi.fn(),
  deleteComment: vi.fn(),
  saveAsFile: vi.fn(),
  markdownToContent: vi.fn(),
  downloadDoc: vi.fn(),
}));
vi.mock("@/lib/api-living-docs", async (orig) => ({ ...(await orig<object>()), ...api }));

import { LivingDoc } from "./living-doc";
import { wordFileId } from "./origin";

const DOC: LivingDocData = {
  id: "d_0123456789abcdef01234567",
  title: "Late supplier memo",
  rev: 3,
  content: {
    type: "doc",
    content: [
      { type: "heading", attrs: { level: 1 }, content: [{ type: "text", text: "Late supplier memo" }] },
      { type: "paragraph", content: [{ type: "text", text: "Prepared for " }, { type: "text", text: "Vince", marks: [{ type: "bold" }, { type: "comment", attrs: { id: "k1" } }] }] },
      { type: "taskList", content: [{ type: "taskItem", attrs: { checked: false }, content: [{ type: "paragraph", content: [{ type: "text", text: "confirm the date" }] }] }] },
      { type: "table", content: [{ type: "tableRow", content: [{ type: "tableHeader", content: [{ type: "paragraph", content: [{ type: "text", text: "PO" }] }] }] }, { type: "tableRow", content: [{ type: "tableCell", content: [{ type: "paragraph", content: [{ type: "text", text: "PO100" }] }] }] }] },
    ],
  },
  mode: "edit",
  origin: { kind: "file", file_id: "f_0123456789abcdef01234567", name: "Memo.docx" },
  created_at: "2026-12-14T20:00:00.000000Z",
  updated_at: "2026-12-14T20:00:00.000000Z",
  comments: [{ id: "k1", body: "Is this the right person?", quote: "Vince", by: "Ana", at: "2026-12-14T20:01:00.000000Z", resolved: false, replies: [{ id: "r1", body: "Yes", by: "Ben", at: "2026-12-14T20:02:00.000000Z" }] }],
  import_notes: [{ kind: "chart", count: 2, what: "charts" }],
  file: null,
  role: "own",
  versions: [{ n: 1, rev: 1, at: "2026-12-14T20:00:00.000000Z", by: "Ana", label: "Opened from Memo.docx" }],
};

beforeEach(() => {
  Object.values(api).forEach((f) => f.mockReset());
});

describe("LivingDoc", () => {
  it("opens the document with its own structure, comments and what the Word file had that it does not show", async () => {
    api.openDoc.mockResolvedValue(DOC);
    render(<LivingDoc origin={{ file_id: "f_0123456789abcdef01234567" }} name="Memo.docx" />);
    const doc = await screen.findByTestId("living-doc");
    await waitFor(() => expect(within(doc).getByRole("heading", { level: 1 })).toHaveTextContent("Late supplier memo"));
    expect(doc.querySelector("ul[data-type='taskList']")).not.toBeNull();
    expect(doc.querySelector("table th")).toHaveTextContent("PO");
    expect(doc.querySelector(".ld-comment[data-comment-id='k1']")).toHaveTextContent("Vince");
    expect(screen.getByTestId("living-doc-import-notes")).toHaveTextContent("2 × charts");
    const thread = within(screen.getByTestId("living-doc-comments")).getByTestId("living-doc-thread");
    expect(thread).toHaveTextContent("Is this the right person?");
    expect(thread).toHaveTextContent("Yes");
    expect(api.openDoc).toHaveBeenCalledWith({ file_id: "f_0123456789abcdef01234567" }, expect.anything());
  });

  it("puts no inline <style> in the page (the app's CSP refuses it: a console error on every open, 12-18 walk)", async () => {
    api.openDoc.mockResolvedValue(DOC);
    document.head.querySelectorAll("style[data-tiptap-style]").forEach((s) => s.remove());
    render(<LivingDoc origin={{ file_id: "f_0123456789abcdef01234567" }} name="Memo.docx" />);
    const doc = await screen.findByTestId("living-doc");
    await waitFor(() => expect(within(doc).getByRole("heading", { level: 1 })).toHaveTextContent("Late supplier memo"));
    expect(document.head.querySelector("style[data-tiptap-style]")).toBeNull();
  });

  it("saves from its revision, and a document changed elsewhere is reloaded and said, never written over", async () => {
    api.openDoc.mockResolvedValue(DOC);
    api.saveDoc.mockResolvedValueOnce({ ok: true, doc: { ...DOC, rev: 4, mode: "suggest" } });
    render(<LivingDoc origin={{ markdown: "# x", answer_id: "a1" }} />);
    const mode = await screen.findByTestId("living-doc-mode");
    await userEvent.click(mode);
    await userEvent.click(await screen.findByRole("menuitemradio", { name: /Suggesting/ }));
    await waitFor(() => expect(api.saveDoc).toHaveBeenCalledTimes(1), { timeout: 8000 });
    const [id, body] = api.saveDoc.mock.calls[0];
    expect(id).toBe(DOC.id);
    expect(body).toMatchObject({ rev: 3, mode: "suggest" });
    expect(body.content.type).toBe("doc");
    await waitFor(() => expect(screen.getByTestId("living-doc-status")).toHaveTextContent("Saved"));

    api.saveDoc.mockResolvedValueOnce({ ok: false, changed: true });
    api.getDoc.mockResolvedValueOnce({ ...DOC, rev: 9, content: { type: "doc", content: [{ type: "paragraph", content: [{ type: "text", text: "Changed elsewhere" }] }] } });
    await userEvent.click(screen.getByTestId("living-doc-mode"));
    await userEvent.click(await screen.findByRole("menuitemradio", { name: /Editing/ }));
    await waitFor(() => expect(api.saveDoc).toHaveBeenCalledTimes(2), { timeout: 8000 });
    expect(api.saveDoc.mock.calls[1][1]).toMatchObject({ rev: 4, mode: "edit" });
    expect(await screen.findByRole("alert")).toHaveTextContent("changed in another window");
    await waitFor(() => expect(screen.getByTestId("living-doc").querySelector(".ProseMirror")).toHaveTextContent("Changed elsewhere"));
  });

  it("puts nothing on the page but the document: no title block, date or people", async () => {
    api.openDoc.mockResolvedValue(DOC);
    render(<LivingDoc origin={{ file_id: "f_0123456789abcdef01234567" }} />);
    const doc = await screen.findByTestId("living-doc");
    await waitFor(() => expect(doc.querySelector(".ProseMirror h1")).toHaveTextContent("Late supplier memo"));
    const page = doc.querySelector(".ld-doc") as HTMLElement;
    expect(page.querySelectorAll("h1")).toHaveLength(1);   // the document's own heading only
    expect([...page.querySelectorAll("textarea, input")].filter((e) => !e.closest(".ProseMirror"))).toHaveLength(0);
    expect(page.textContent).not.toMatch(/Ana/);
  });

  it("a document that cannot be opened says why; a colleague's file in a shared chat shows nothing", async () => {
    const { ApiError } = await import("@/lib/errors");
    api.openDoc.mockRejectedValue(new ApiError(404, "not_found", undefined, "That file is not one of yours."));
    const { container, rerender } = render(<LivingDoc origin={{ file_id: "f_0123456789abcdef01234567" }} quietIfNotFound />);
    await waitFor(() => expect(api.openDoc).toHaveBeenCalled());
    await waitFor(() => expect(container).toBeEmptyDOMElement());
    rerender(<LivingDoc origin={{ file_id: "f_aaaaaaaaaaaaaaaaaaaaaaaa" }} />);
    expect(await screen.findByTestId("living-doc-error")).toHaveTextContent("could not be opened");
  });
});

describe("wordFileId", () => {
  it("is a Word file Ask made for the reader, nothing else", () => {
    expect(wordFileId({ kind: "docx", download_url: "/api/instruct/files/f_0123456789abcdef01234567" })).toBe("f_0123456789abcdef01234567");
    expect(wordFileId({ kind: "DOCX", download_url: "/api/instruct/files/f_0123456789abcdef01234567?x=1" })).toBe("f_0123456789abcdef01234567");
    expect(wordFileId({ kind: "pdf", download_url: "/api/instruct/files/f_0123456789abcdef01234567" })).toBeNull();
    expect(wordFileId({ kind: "docx", download_url: "https://evil.example/api/instruct/files/f_0123456789abcdef01234567" })).toBeNull();
    expect(wordFileId({ kind: "docx", download_url: "/api/files/original?handle=x" })).toBeNull();
  });
});
