import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";

const apiMocks = vi.hoisted(() => ({
  getAutopilotColleagues: vi.fn(),
  handAutopilotItem: vi.fn(),
  invalidateAssistCaches: vi.fn(),
}));

vi.mock("@/lib/api", () => ({
  getAutopilotColleagues: apiMocks.getAutopilotColleagues,
  handAutopilotItem: apiMocks.handAutopilotItem,
  invalidateAssistCaches: apiMocks.invalidateAssistCaches,
}));

import { HandedBanner, PassToTeammate } from "./pass-to-teammate";
import { itemTrail } from "@/app/_core/trail";
import type { PreparedItem } from "@/lib/api";

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("PassToTeammate and HandedBanner", () => {
  it("loads colleagues lazily on click and passes an item with an optional note", async () => {
    apiMocks.getAutopilotColleagues.mockResolvedValue({
      people: [
        { key: "k_alex", name: "Alex Rivera" },
        { key: "k_sam", name: "Sam Patel" },
      ],
    });
    apiMocks.handAutopilotItem.mockResolvedValue({ items: [] });

    const onPassed = vi.fn();
    const onTell = vi.fn();
    render(<PassToTeammate itemId="m_100481" onPassed={onPassed} onTell={onTell} />);

    // Zero network calls before clicking Pass to...
    expect(apiMocks.getAutopilotColleagues).not.toHaveBeenCalled();

    await userEvent.click(screen.getByTestId("item-pass-btn"));
    const popover = screen.getByTestId("item-pass-popover");
    expect(popover.className).toContain("bg-[var(--w-canvas)]");
    expect(popover.className).toContain("border-[var(--w-line-2)]");
    expect(popover.className).toContain("shadow-[var(--w-shadow-2)]");
    expect(popover.className).not.toContain("bg-[var(--w-surface)]");
    expect(await screen.findByTestId("item-pass-person-k_alex")).toBeInTheDocument();

    await userEvent.type(screen.getByTestId("item-pass-note"), "Check delivery date");
    await userEvent.click(screen.getByTestId("item-pass-person-k_alex"));

    await waitFor(() => {
      expect(apiMocks.handAutopilotItem).toHaveBeenCalledWith("m_100481", "k_alex", "Check delivery date");
    });
    expect(apiMocks.invalidateAssistCaches).toHaveBeenCalled();
    expect(onPassed).toHaveBeenCalledWith("Alex Rivera", "Check delivery date");
    expect(onTell).toHaveBeenCalledWith('Passed to Alex Rivera: "Check delivery date"');
  });

  it("renders HandedBanner for incoming and outgoing handoffs", () => {
    const { rerender } = render(<HandedBanner handedFrom="Jordan Lee: Confirm ETA" />);
    expect(screen.getByTestId("item-handed-banner")).toHaveTextContent("Passed to you by Jordan Lee: Confirm ETA");

    rerender(<HandedBanner handedTo="Alex Rivera (Confirm ETA)" />);
    expect(screen.getByTestId("item-handed-banner")).toHaveTextContent("Passed to Alex Rivera (Confirm ETA)");
  });
});

describe("itemTrail preference fidelity", () => {
  it("excludes unused related memory from 'Drafted with your preferences'", () => {
    const item = {
      item_id: "m_chat_1",
      kind: "reply",
      channel: "teams",
      sender: "Colleague",
      created_at: "2026-12-01T12:00:00Z",
      summary: "Kindly go through these docs",
      body: "On it.",
      to: [],
      cc: [],
      facts: [],
      used_for_draft: {
        memory: [],
        related: [{ id: 1, text: "I prefer answers with the PO number first" }],
        template: null,
      },
    } as unknown as PreparedItem;

    const trail = itemTrail(item, []);
    expect(trail.find((e) => e.title === "Drafted with your preferences")).toBeUndefined();
  });

  it("still shows preferences that actually applied in used_for_draft.memory", () => {
    const item = {
      item_id: "m_po_1",
      kind: "reply",
      channel: "mail",
      sender: "Supplier",
      created_at: "2026-12-01T12:00:00Z",
      summary: "PO 100481 update",
      body: "PO 100481 — thanks.",
      to: [],
      cc: [],
      facts: [],
      used_for_draft: {
        memory: [{ id: 1, text: "I prefer answers with the PO number first" }],
        related: [{ id: 2, text: "Unrelated note" }],
        template: null,
      },
    } as unknown as PreparedItem;

    const trail = itemTrail(item, []);
    const mem = trail.find((e) => e.title === "Drafted with your preferences");
    expect(mem).toBeDefined();
    expect(mem?.detail).toContain("I prefer answers with the PO number first");
    expect(mem?.detail).not.toContain("Unrelated note");
  });
});
