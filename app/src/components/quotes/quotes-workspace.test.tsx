import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const viewAsState = vi.hoisted(() => ({
  current: null as { key: string; name: string } | null,
  listeners: new Set<() => void>(),
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => new URLSearchParams(),
}));

vi.mock("@/lib/view-as", () => ({
  viewingAs: () => viewAsState.current,
  onViewingAs: (fn: () => void) => {
    viewAsState.listeners.add(fn);
    return () => {
      viewAsState.listeners.delete(fn);
    };
  },
}));

const apiMocks = vi.hoisted(() => ({
  listQuotes: vi.fn(),
  getQuote: vi.fn(),
}));

vi.mock("./quotes-api", async (orig) => ({
  ...(await orig<typeof import("./quotes-api")>()),
  listQuotes: (...a: unknown[]) => apiMocks.listQuotes(...a),
  getQuote: (...a: unknown[]) => apiMocks.getQuote(...a),
}));

vi.mock("@/components/ui/toolbar", () => ({
  Toolbar: ({ title, actions }: { title: string; actions?: React.ReactNode }) => (
    <header>
      <h1>{title}</h1>
      <div>{actions}</div>
    </header>
  ),
}));

import { QuotesWorkspace } from "./quotes-workspace";

beforeEach(() => {
  viewAsState.current = null;
  viewAsState.listeners.clear();
  apiMocks.listQuotes.mockReset();
  apiMocks.getQuote.mockReset();
});

afterEach(() => {
  cleanup();
});

describe("QuotesWorkspace View-As fail-closed behavior", () => {
  it("skips quote API reads, hides New quote buttons, and shows a View-As notice when viewing as another user", () => {
    viewAsState.current = { key: "emp-1", name: "Vince" };

    render(<QuotesWorkspace />);

    expect(apiMocks.listQuotes).not.toHaveBeenCalled();
    expect(apiMocks.getQuote).not.toHaveBeenCalled();
    expect(screen.getByTestId("quotes-view-as-notice")).toBeInTheDocument();
    expect(screen.queryByTestId("quotes-new-btn")).toBeNull();
    expect(screen.queryByTestId("quotes-empty-new-btn")).toBeNull();
    expect(screen.queryByTestId("quotes-empty-state")).toBeNull();
  });

  it("clears loaded owner quotes immediately when entering View-As without issuing a spurious 403 read", async () => {
    apiMocks.listQuotes.mockResolvedValue({
      items: [
        {
          id: "q-owner-1",
          customer: "Harbor Naturals",
          product: "Lavender Wash",
          status: "draft",
          version: 1,
          updated_at: "2026-12-03T10:00:00Z",
          headline: { quantity: "48", unit: "CSE", price: "45.00", margin_pct: "32.0", making_money: true },
        },
      ],
    });
    apiMocks.getQuote.mockResolvedValue({
      status: "ok",
      draft: {
        id: "q-owner-1",
        status: "draft",
        version: 1,
        updated_at: "2026-12-03T10:00:00Z",
        customer: { name: "Harbor Naturals", customer_code: "HARB" },
        product: { name: "Lavender Wash" },
        assumptions: [],
        selected: "A",
        options: [],
      },
      figures: { currency: "CAD", selected: "A", options: [] },
      headline: { quantity: "48", unit: "CSE", price: "45.00", margin_pct: "32.0", making_money: true },
    });

    render(<QuotesWorkspace />);

    await waitFor(() => expect(screen.getByTestId("quotes-list-rail")).toHaveTextContent("Harbor Naturals"));
    expect(apiMocks.listQuotes).toHaveBeenCalledTimes(1);

    act(() => {
      viewAsState.current = { key: "emp-2", name: "Maya" };
      for (const fn of viewAsState.listeners) fn();
    });

    await waitFor(() => expect(screen.getByTestId("quotes-view-as-notice")).toBeInTheDocument());
    expect(screen.queryByText("Harbor Naturals")).toBeNull();
    expect(screen.queryByTestId("quotes-new-btn")).toBeNull();
    // Still only 1 call from owner mode — zero spurious View-As fetch!
    expect(apiMocks.listQuotes).toHaveBeenCalledTimes(1);
  });
});
