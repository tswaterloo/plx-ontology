import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

const sentRequests: Record<string, unknown>[] = [];
let mockSearchParams = new URLSearchParams();

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  useSearchParams: () => mockSearchParams,
}));

vi.mock("@/components/ask-chats", () => ({
  AskChatList: () => <div data-testid="mock-chat-list" />,
}));

vi.mock("@/lib/api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("@/lib/api")>();
  return {
    ...actual,
    askOptionality: vi.fn(async () => ({
      modes: [],
      commands: [],
      display_formats: [],
      mcp_sources: [],
      departments: [],
      skills: [
        {
          id: "purchasing-late-pos",
          label: "Late POs",
          department: "purchasing",
          command: "/late-pos",
          mode: "fast",
          default_format: "table",
          recommended_sources: ["erp", "mail"],
          description: "List late purchase orders",
          prompt_prefix: "Show all late purchase orders with days overdue",
          kind: "department_skill",
          read_only: true,
        },
      ],
      template_kinds: [],
      measures_count: 1,
    })),
    ask: vi.fn((req: Record<string, unknown>) => {
      sentRequests.push(req);
      return (async function* () {
        yield {
          event: "answer",
          data: {
            answer_id: "ans-opt-1",
            conversation_id: "conv-opt-1",
            question: String(req.question ?? ""),
            outcome: "answered",
            direct_answer: "Summary.\n\n| PO | Supplier | Days Late |\n| --- | --- | --- |\n| PO-2001 | West Co | 7 |",
            facts: [],
            not_found: [],
            hidden: { count: 0 },
            freshness: {},
            cited: [
              {
                about: "Late POs",
                query: "SELECT po_number, supplier, days_late FROM late_pos",
                as_of: "2026-11-28T12:00:00Z",
                records: 1,
                columns: ["po_number", "supplier", "days_late"],
                rows: [["PO-2001", "West Co", "7"]],
              },
            ],
          },
        };
      })();
    }),
    suggest: vi.fn(async () => ({ query: "", source: "fixture", took_ms: 1, suggestions: [] })),
    warmAsk: vi.fn(),
    resetWarmAsk: vi.fn(),
    getWorkThread: vi.fn(async () => ({ events: [] })),
    saveInsight: vi.fn(async () => ({ ok: true })),
    getHome: vi.fn(async () => ({ items: [], needs: [], recent_questions: [], greeting: "" })),
    me: vi.fn(async () => ({ employee: { name: "Demo", role: "owner", email: "demo@example.com" }, signing_out: false })),
    unreadCount: vi.fn(async () => 0),
    askChats: vi.fn(async () => ({ chats: [] })),
  };
});

import AskPage from "@/app/(w)/ask/page";
import { resetThreadStoreForTests } from "@/lib/thread";
import { resetWarmAsk } from "@/lib/api";

describe("/ask page optionality & display switcher integration", () => {
  beforeEach(() => {
    sentRequests.length = 0;
    mockSearchParams = new URLSearchParams();
    resetThreadStoreForTests();
    resetWarmAsk();
  });

  it("initializes AskOptionalityState from URL query params, runs the expanded request, and shows the answer with no view tabs", async () => {
    mockSearchParams = new URLSearchParams(
      "q=%2Fbrief+margin&mode=deep&format=table&sources=erp,mail&skill=purchasing-late-pos",
    );

    render(<AskPage />);

    await waitFor(() => {
      expect(sentRequests).toHaveLength(1);
    });

    expect(sentRequests[0]).toMatchObject({
      question: "Prepare an executive brief covering status, quantified exposure, and owners for: margin",
      mode: "deep",
      display_format: "table",
      skill: "purchasing-late-pos",
      sources: ["erp", "mail"],
      deep: true,
    });

    // no view tabs (owner 12-09): the answer's own table is inline whatever format was asked
    await waitFor(() => {
      expect(screen.getByTestId("simple-answer")).toHaveTextContent("PO-2001");
    });
    expect(screen.queryByTestId("ask-display-switcher")).toBeNull();
    expect(screen.getByTestId("ask-command-bar-slot")).toBeInTheDocument();
  });

  it("submits slash command from the AskBox composer while keeping clean user UI", async () => {
    const user = userEvent.setup();
    render(<AskPage />);

    await waitFor(() => {
      expect(screen.getByTestId("ask-command-bar-slot")).toBeInTheDocument();
    });

    const box = screen.getByRole("combobox");
    await user.click(box);
    await user.type(box, "/excel overdue invoices");
    await user.keyboard("{Enter}");

    await waitFor(() => {
      expect(sentRequests).toHaveLength(1);
    });

    expect(sentRequests[0]).toMatchObject({
      mode: "deep",
      display_format: "table",
      deep: true,
    });
    expect(String(sentRequests[0].question)).toContain("overdue invoices");
    expect(screen.getByTestId("user-question")).toHaveTextContent("overdue invoices");
  });

  it("coerces retired ?mode=fast query parameter cleanly to auto", async () => {
    mockSearchParams = new URLSearchParams("q=Open+POs&mode=fast");
    render(<AskPage />);
    await waitFor(() => {
      expect(sentRequests).toHaveLength(1);
    });
    expect(sentRequests[0].mode).toBeUndefined();
    expect(sentRequests[0].deep).toBeUndefined();
  });

  it("omits stale slash-command hint from the Ask composer placeholder", async () => {
    render(<AskPage />);
    const box = await screen.findByRole("combobox");
    const placeholder = box.getAttribute("placeholder") ?? "";
    expect(placeholder).toContain("@ for customers, POs, or orders");
    expect(placeholder).not.toMatch(/\/\s*for\s+commands/i);
  });
});
