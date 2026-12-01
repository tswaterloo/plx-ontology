import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AskEvent } from "@/lib/types";
import { CompanionBot, describePageContext } from "./companion-bot";

const mockPush = vi.fn();
let mockPathname = "/";

vi.mock("next/navigation", () => ({
  usePathname: () => mockPathname,
  useRouter: () => ({ push: mockPush }),
}));

const mockAsk = vi.fn();
vi.mock("@/lib/api", () => ({
  ask: (...args: unknown[]) => mockAsk(...args),
}));

describe("describePageContext", () => {
  it("formats object record routes into clear labels and tailored prompts", () => {
    const info = describePageContext("/object/PurchaseOrder/PurchaseOrder%3Abc%3A106001", "");
    expect(info.label).toBe("Looking at Purchase order 106001");
    expect(info.objectId).toBe("PurchaseOrder:bc:106001");
    expect(info.prompts).toHaveLength(3);
  });

  it("formats Home and domain routes cleanly", () => {
    expect(describePageContext("/", "").label).toBe("Looking at Home");
    expect(describePageContext("/late", "").label).toBe("Looking at Purchasing");
    expect(describePageContext("/insights", "").label).toBe("Looking at Charts");
  });
});

describe("CompanionBot", () => {
  beforeEach(() => {
    mockPathname = "/";
    mockPush.mockReset();
    mockAsk.mockReset();
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("hides completely on /ask so it never crowds the full Ask page", () => {
    mockPathname = "/ask";
    const { container } = render(<CompanionBot />);
    expect(container.firstChild).toBeNull();
  });

  it("opens and closes via the floating orb button, Cmd+J, and Escape", () => {
    render(<CompanionBot />);
    const orb = screen.getByTestId("companion-orb-btn");
    const panel = screen.getByTestId("companion-panel");

    expect(panel).toHaveAttribute("data-open", "false");

    fireEvent.click(orb);
    expect(panel).toHaveAttribute("data-open", "true");
    expect(screen.getByTestId("companion-context-pill")).toHaveTextContent("Looking at Home");

    fireEvent.keyDown(window, { key: "Escape" });
    expect(panel).toHaveAttribute("data-open", "false");

    fireEvent.keyDown(window, { key: "j", metaKey: true });
    expect(panel).toHaveAttribute("data-open", "true");
  });

  it("streams an answer from /api/ask, supports New chat, and expands in Ask", async () => {
    mockPathname = "/object/PurchaseOrder/PurchaseOrder%3Abc%3A106001";
    mockAsk.mockImplementation(async function* (): AsyncGenerator<AskEvent> {
      yield { event: "status", data: { elapsed_ms: 100, message: "Reading PO 106001", step: "reading" } };
      yield { event: "token", data: { text: "PO-106001 ships ", whole: false } };
      yield { event: "token", data: { text: "on Friday.", whole: false } };
      yield {
        event: "answer",
        data: {
          conversation_id: "conv-123",
          question: "Summarize this purchase order and ETA",
          direct_answer: "PO-106001 ships on Friday.",
          cited: [],
          facts: [],
        } as unknown as Extract<AskEvent, { event: "answer" }>["data"],
      };
    });

    render(<CompanionBot />);
    fireEvent.click(screen.getByTestId("companion-orb-btn"));

    expect(screen.getByTestId("companion-context-pill")).toHaveTextContent("Looking at Purchase order 106001");

    const quickPrompts = screen.getByTestId("companion-quick-prompts");
    const firstPrompt = quickPrompts.querySelector("button")!;
    await act(async () => {
      fireEvent.click(firstPrompt);
    });

    await waitFor(() => {
      expect(screen.getByText(/ships on Friday/i)).toBeInTheDocument();
    });

    expect(mockAsk).toHaveBeenCalledWith(
      expect.objectContaining({
        object_id: "PurchaseOrder:bc:106001",
      }),
      expect.any(AbortSignal),
    );

    // Expand in Ask should route to /ask?c=conv-123
    fireEvent.click(screen.getByTestId("companion-expand-ask"));
    expect(mockPush).toHaveBeenCalledWith("/ask?c=conv-123");

    // Re-open and clear chat
    fireEvent.click(screen.getByTestId("companion-orb-btn"));
    fireEvent.click(screen.getByTestId("companion-new-chat"));
    expect(screen.queryByTestId("companion-turn")).not.toBeInTheDocument();
  });
});
