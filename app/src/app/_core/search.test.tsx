import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { SuggestResponse } from "@/lib/types";

const apiMocks = vi.hoisted(() => ({
  suggest: vi.fn(),
  peekFresh: vi.fn(),
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  suggest: (...a: unknown[]) => apiMocks.suggest(...a),
  peekFresh: (...a: unknown[]) => apiMocks.peekFresh(...a),
}));

import { useRecordSearch } from "./search";

function Harness({ q }: { q: string }) {
  const { hits, searching, searchError, retrySearch } = useRecordSearch(q);
  return (
    <div>
      <span data-testid="searching">{searching ? "yes" : "no"}</span>
      <span data-testid="error">{searchError ?? ""}</span>
      <span data-testid="hits">{(hits ?? []).map((h) => h.label).join(",")}</span>
      <button type="button" onClick={retrySearch}>
        Retry
      </button>
    </div>
  );
}

beforeEach(() => {
  vi.useFakeTimers();
  apiMocks.suggest.mockReset();
  apiMocks.peekFresh.mockReset().mockReturnValue(null);
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("useRecordSearch error visibility, retry, and cache reset", () => {
  it("surfaces searchError on failure, retries on demand, clears error immediately on query change, and keeps peekFresh cache working after retry", async () => {
    apiMocks.suggest
      .mockRejectedValueOnce(new Error("Search backend down"))
      .mockResolvedValueOnce({
        query: "PO 106001",
        source: "projection",
        took_ms: 4,
        suggestions: [{ object_id: "PurchaseOrder:bc:106001", label: "PO 106001", type: "PurchaseOrder", match: "exact", open_url: "/po/106001", score: 1 }],
      } satisfies SuggestResponse);

    const { rerender } = render(<Harness q="PO 106001" />);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(screen.getByTestId("error")).toHaveTextContent("Search backend down");
    expect(apiMocks.suggest).toHaveBeenCalledTimes(1);

    // Clicking Retry bypasses cache and re-runs suggest for the same query
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(screen.getByTestId("error")).toHaveTextContent("");
    expect(screen.getByTestId("hits")).toHaveTextContent("PO 106001");
    expect(apiMocks.suggest).toHaveBeenCalledTimes(2);

    // Typing a new query that has a fresh cache entry hits peekFresh immediately (retry nonce reset per query!)
    apiMocks.peekFresh.mockReturnValueOnce({
      query: "Harbor",
      source: "projection",
      took_ms: 2,
      suggestions: [{ object_id: "Customer:bc:HARB", label: "Harbor Naturals", type: "Customer", match: "prefix", open_url: "/account?kind=customer&h=HARB", score: 1 }],
    } satisfies SuggestResponse);

    rerender(<Harness q="Harbor" />);
    expect(screen.getByTestId("hits")).toHaveTextContent("Harbor Naturals");
    expect(apiMocks.suggest).toHaveBeenCalledTimes(2);

    // Changing query while an error is shown clears searchError immediately (before debounce)
    apiMocks.suggest.mockRejectedValueOnce(new Error("Temporary timeout"));
    rerender(<Harness q="SO 9999" />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(150);
    });
    expect(screen.getByTestId("error")).toHaveTextContent("Temporary timeout");

    rerender(<Harness q="SO 99991" />);
    expect(screen.getByTestId("error")).toHaveTextContent("");
  });
});
