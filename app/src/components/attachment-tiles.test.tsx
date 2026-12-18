import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ATTACHMENT_ONLY_WIRE_PROMPT, isAttachmentOnlyFallback, type Attachment } from "@/lib/attachments";
import { AttachmentTiles, fromAttachments, turnTiles } from "./attachment-tiles";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

const fetchApiFile = vi.fn();
vi.mock("@/lib/api", async (orig) => ({ ...(await orig<typeof import("@/lib/api")>()), fetchApiFile: (...a: unknown[]) => fetchApiFile(...a) }));
const openHref = vi.fn();
vi.mock("@/lib/api-links", async (orig) => ({ ...(await orig<typeof import("@/lib/api-links")>()), openHref: (...a: unknown[]) => openHref(...a) }));

const reads: { done: (a: Attachment[]) => void }[] = [];
vi.mock("@/lib/attachments", async (orig) => ({
  ...(await orig<typeof import("@/lib/attachments")>()),
  addFiles: (_files: Iterable<File>, have: Attachment[]) =>
    new Promise((resolve) => {
      reads.push({ done: (added) => resolve({ next: [...have, ...added], problems: [] }) });
    }),
}));

import { AskBox } from "./ask-box";

describe("AttachmentTiles", () => {
  it("shows a reopened chat's pasted image from the server's kept copy, read with the session, and opens it", async () => {
    // 12-16: a reopened chat had no copy of a pasted image (only this tab's own blob): the
    // answer names the kept copy, read through the session (a Microsoft reader's token)
    URL.createObjectURL = vi.fn(() => "blob:kept-1");
    URL.revokeObjectURL = vi.fn();
    fetchApiFile.mockResolvedValue(new Response(new Blob(["png"], { type: "image/png" })));
    const kept = [
      { name: "Pasted image 1.png", size: 120, kind: "image", file_id: "f_" + "a".repeat(24) },
      { name: "rates.pdf", size: 900, kind: "pdf", file_id: "f_" + "b".repeat(24) },
      { name: "old.png", size: 5, kind: "image", file_id: null },
    ];
    render(<AttachmentTiles items={turnTiles(undefined, kept, "t1")} />);
    const img = await screen.findByTestId("attachment-kept-image");
    expect(img).toHaveAttribute("src", "blob:kept-1");
    expect(fetchApiFile).toHaveBeenCalledWith("/api/instruct/files/f_" + "a".repeat(24), expect.anything());
    fireEvent.click(screen.getByRole("button", { name: "Open Pasted image 1.png" }));
    expect(openHref).toHaveBeenCalledWith("/api/instruct/files/f_" + "a".repeat(24));
    fireEvent.click(screen.getByRole("button", { name: "Open rates.pdf" }));
    expect(openHref).toHaveBeenLastCalledWith("/api/instruct/files/f_" + "b".repeat(24));
    // a file with no kept copy is named, never a broken link
    expect(screen.getByText("old.png")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Open old.png" })).toBeNull();
    // a turn sent from this tab keeps its own picture, and its kept copy once the answer names it
    const sent = turnTiles([{ id: "x", name: "rates.pdf", size: 900, image: false, upload: "c".repeat(32) }], kept, "t2");
    expect(sent).toEqual([expect.objectContaining({ name: "rates.pdf", url: "/api/instruct/files/f_" + "b".repeat(24) })]);
  });

  it("renders square image thumbnails and badged document tiles with remove controls", () => {
    const onRemove = vi.fn();
    const items = fromAttachments([
      {
        id: "img-1",
        name: "bottle-sample.png",
        size: 48200,
        image: true,
        upload: "a".repeat(32),
        previewUrl: "blob:https://example.test/img-1",
      },
      {
        id: "pdf-1",
        name: "freight-invoice-2026.pdf",
        size: 120400,
        image: false,
        upload: "b".repeat(32),
      },
      {
        id: "xlsx-1",
        name: "pricing-tiers.xlsx",
        size: 11400,
        image: false,
        upload: "c".repeat(32),
      },
    ]);

    render(<AttachmentTiles items={items} onRemove={onRemove} />);

    expect(screen.getAllByTestId("attachment-tile")).toHaveLength(3);
    const thumb = screen.getByRole("img", { name: "bottle-sample.png" });
    expect(thumb).toHaveAttribute("src", "blob:https://example.test/img-1");
    expect(screen.getByText("PDF")).toBeInTheDocument();
    expect(screen.getByText("XLSX")).toBeInTheDocument();
    expect(screen.getByText("freight-invoice-2026.pdf")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Remove pricing-tiers.xlsx" }));
    expect(onRemove).toHaveBeenCalledWith("xlsx-1");
  });

  it("identifies both the neutral wire prompt and legacy fallback string as attachment-only", () => {
    expect(isAttachmentOnlyFallback(ATTACHMENT_ONLY_WIRE_PROMPT)).toBe(true);
    expect(isAttachmentOnlyFallback("What does this show?")).toBe(true);
    expect(isAttachmentOnlyFallback("Summarize freight charges on page 2")).toBe(false);
  });

  it("submits file-only prompts with the neutral wire prompt instead of 'What does this show?'", async () => {
    reads.length = 0;
    const onSubmit = vi.fn();
    render(<AskBox onSubmit={onSubmit} attachable />);
    fireEvent.change(screen.getByTestId("attach-input"), {
      target: { files: [new File(["x"], "quote.xlsx", { type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" })] },
    });
    await waitFor(() => expect(reads.length).toBe(1));
    await act(async () =>
      reads[0].done([{ id: "f1", name: "quote.xlsx", size: 4096, image: false, upload: "d".repeat(32) }]),
    );
    await screen.findByText("quote.xlsx");
    fireEvent.click(screen.getByRole("button", { name: "Ask" }));
    expect(onSubmit).toHaveBeenCalledTimes(1);
    expect(onSubmit.mock.calls[0][0]).toBe(ATTACHMENT_ONLY_WIRE_PROMPT);
    expect(onSubmit.mock.calls[0][0]).not.toBe("What does this show?");
  });
});
