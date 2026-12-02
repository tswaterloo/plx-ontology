import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ATTACHMENT_ONLY_WIRE_PROMPT, isAttachmentOnlyFallback, type Attachment } from "@/lib/attachments";
import { AttachmentTiles, fromAttachments } from "./attachment-tiles";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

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
