import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const read = vi.fn();
vi.mock("@/lib/api", () => ({ readPath: (...a: unknown[]) => read(...a), preparePoUpdates: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));

import type { Answer } from "@/lib/types";
import { AskDisplaySwitcher } from "./ask-display-switcher";

const ANSWER = {
  answer_id: "a1",
  question: "where is PO 5950",
  outcome: "answered",
  direct_answer: "PO 5950 shipped on 1 Dec 2026.",
  hidden: { count: 0 },
  state_cards: [{ kind: "po_lifecycle", ref: "5950" }],
} as unknown as Answer;

describe("an answer's Cards view", () => {
  it("shows the live lifecycle of the PO the answer read, read as the person", async () => {
    read.mockResolvedValueOnce({
      as_of: "2026-12-02", events_status: "ok",
      items: [{
        po_number: "PO100873", supplier_po_number: "PO5950", po_handle: "api://po/1", open_url: "/po/PO100873",
        supplier: "Harbor Cartons", status: "open", order_date: "2026-11-20", eta_date: "2026-12-01", stage: "shipped",
        mine: true, updates: [],
        steps: [{ step: "shipped", state: "found", date: "2026-12-01", detail: "Shipped", confidence: "high",
          citations: [{ kind: "email", handle: "graph-mail://box/m1@x", label: "Re: PO#5950", date: "2026-12-01",
            snippet: "shipped today", open_url: "/source?handle=x" }] }],
      }],
    });
    render(<AskDisplaySwitcher answer={ANSWER} view="cards" />);
    const step = await screen.findByTestId("lifecycle-step");
    expect(step).toHaveTextContent("“shipped today”");
    expect(read).toHaveBeenCalledWith("/api/po/lifecycle?po=5950", expect.anything());
    expect(screen.queryByText(/No card items/)).toBeNull();
  });

  it("shows no live card for an answer that read none", () => {
    render(<AskDisplaySwitcher answer={{ ...ANSWER, state_cards: [] } as Answer} view="cards" />);
    expect(screen.queryByTestId("answer-state-cards")).toBeNull();
  });
});
