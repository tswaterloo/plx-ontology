import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { WhyDidItChange, clearWhyCache, dedupeWhyRanking, rowCurrency } from "./why";
import * as api from "@/lib/api";

afterEach(() => {
  clearWhyCache();
  vi.restoreAllMocks();
});

describe("why did this change", () => {
  it("shows each step as it is read and keeps the answer so far when stopped", async () => {
    let finish: () => void = () => undefined;
    vi.spyOn(api, "streamWhy").mockImplementation((_id, on, signal) => new Promise<void>((resolve, reject) => {
      on({ step: 1, of: 3, says: "How Revenue changed", answer: "Revenue: 55 now against 5 before, a change of 50" });
      signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      finish = resolve;
    }));
    render(<WhyDidItChange id="measure_revenue" testId="why" />);
    fireEvent.click(screen.getByText("Why did this change?"));
    await waitFor(() => expect(screen.getByTestId("why-step-1")).toBeTruthy());
    expect(screen.getByTestId("why-answer").textContent).toContain("So far: Revenue: 55 now against 5 before");
    fireEvent.click(screen.getByText("Answer now"));
    await waitFor(() => expect(screen.getByTestId("why-answer").textContent).toContain("Answer so far: Revenue: 55"));
    expect(screen.queryByText("Answer now")).toBeNull();
    finish();
  });

  it("says where it stopped when a step could not be read", async () => {
    vi.spyOn(api, "streamWhy").mockImplementation(async (_id, on) => {
      on({ step: 1, of: 3, says: "How Revenue changed", answer: "Revenue: up" });
      on({ step: 2, of: 3, says: "Which dimension holds the change", answer: "Revenue: up", error: { code: "insight_too_slow", message: "slow", status: 504 } });
    });
    render(<WhyDidItChange id="measure_revenue" testId="why" />);
    fireEvent.click(screen.getByText("Why did this change?"));
    await waitFor(() => expect(screen.getByText(/It stopped at step 2/)).toBeTruthy());
  });
});

describe("why: every dimension ranked, each with its parts", () => {
  it("shows each ranked dimension with its figures and reads its parts on the click", async () => {
    const calls: unknown[] = [];
    vi.spyOn(api, "streamWhy").mockImplementation(async (_id, on, _s, ask) => {
      calls.push(ask);
      if (ask?.drill) {
        on({ step: 1, of: 1, says: "parts", columns: ["supplier", "change"], rows: [["DSM", "-40"]], answer: "" });
        return;
      }
      on({ step: 2, of: 3, says: "Which dimension holds the change", answer: "x", ranking: [
        { dimension: "supplier", parts: "10", parts_for_half: "1", top_part: "DSM", top_change: "-40", top_share_of_change_pct: "80.0", whole_change: "-50", unknown_parts: "0", concentration_pct: "10.0" },
        { dimension: "category", parts: "4", parts_for_half: "2", top_part: "Salt", top_change: "-20", top_share_of_change_pct: "40.0", whole_change: "-50", unknown_parts: "0", concentration_pct: "50.0" },
      ] });
    });
    render(<WhyDidItChange id="measure_purchases" testId="why" />);
    fireEvent.click(screen.getByText("Why did this change?"));
    await waitFor(() => expect(screen.getByTestId("why-ranking")).toBeTruthy());
    expect(screen.getByTestId("why-ranking").textContent).toContain("DSM");
    expect(screen.getByTestId("why-ranking").textContent).toContain("Category");
    fireEvent.click(screen.getAllByRole("button", { name: "Breakdown" })[0]);
    await waitFor(() => expect(screen.getByTestId("why-parts-supplier").textContent).toContain("DSM"));
    expect(calls[1]).toEqual({ drill: "supplier" });
  });

  it("ranks non-zero drivers above 0-change Unspecified rows, deduplicates repeated dimensions, and renders currency units", async () => {
    const cleaned = dedupeWhyRanking([
      { dimension: "item_code", parts: "60", parts_for_half: "1", top_part: "none readable", top_change: "0", top_share_of_change_pct: null, whole_change: "0", unknown_parts: "0", concentration_pct: "1.7" },
      { dimension: "customer", parts: "40", parts_for_half: "2", top_part: "PHILLIP ADAM INC (NA)", top_change: "-123985.47", top_share_of_change_pct: "66.9", whole_change: "-185215.19", unknown_parts: "0", concentration_pct: "5.0", revenue_currency: "CAD" } as never,
      { dimension: "item_code", parts: "60", parts_for_half: "3", top_part: "SHJ-002-120", top_change: "-65910.00", top_share_of_change_pct: "35.6", whole_change: "-185215.19", unknown_parts: "0", concentration_pct: "5.0", revenue_currency: "CAD" } as never,
    ]);
    expect(cleaned).toHaveLength(2);
    expect(cleaned[0].dimension).toBe("customer");
    expect(cleaned[0].top_part).toBe("PHILLIP ADAM INC (NA)");
    expect(rowCurrency(cleaned[0])).toBe("CAD");
    expect(cleaned[1].dimension).toBe("item_code");
    expect(cleaned[1].top_part).toBe("SHJ-002-120");

    vi.spyOn(api, "streamWhy").mockImplementation(async (_id, on) => {
      on({
        step: 2,
        of: 3,
        says: "Which dimension holds the change",
        answer: "Revenue invoiced: 186,378.51 now against 656,774.94 before, a change of -470,396.43 USD; None now against None before, a change of 0. It sits most in customer: Diversified (-181,879.68 USD, 38.7% of the whole change).",
        ranking: [
          { dimension: "customer", revenue_currency: "USD", parts: "17", parts_for_half: "3", top_part: "Diversified", top_change: "-181879.68", top_share_of_change_pct: "38.7", whole_change: "-470396.43", unknown_parts: "0", concentration_pct: "17.6" },
        ],
      });
    });
    render(<WhyDidItChange id="measure_revenue" testId="why-ccy" autoStart />);
    const table = await screen.findByTestId("why-ccy-ranking");
    expect(table.querySelectorAll("thead th")).toHaveLength(4);
    expect(table.textContent).toContain("-181,879.68 USD");
    expect(table.textContent).toContain("38.7%");
    const btn = screen.getByRole("button", { name: "Breakdown" });
    expect(btn.className).toContain("shrink-0");
    expect(btn.className).toContain("whitespace-nowrap");
    expect(screen.getByTestId("why-ccy-answer").textContent).not.toContain("None now against None");
  });

  it("reuses cached completed Why steps on remount and refreshes when Read again is clicked", async () => {
    const spy = vi.spyOn(api, "streamWhy").mockImplementation(async (_id, on) => {
      on({ step: 1, of: 1, says: "How Margin changed", answer: "Margin rose by 4.2%" });
    });

    const first = render(<WhyDidItChange id="measure_margin" testId="why-cache" autoStart />);
    await waitFor(() => expect(screen.getByTestId("why-cache-answer").textContent).toContain("Margin rose by 4.2%"));
    expect(spy).toHaveBeenCalledTimes(1);
    first.unmount();

    // Reopening the same tile paints immediately from cache without a second network stream
    render(<WhyDidItChange id="measure_margin" testId="why-cache-2" autoStart />);
    expect(screen.getByTestId("why-cache-2-answer").textContent).toContain("Margin rose by 4.2%");
    expect(spy).toHaveBeenCalledTimes(1);

    // Explicit Read again bypasses cache and streams fresh
    fireEvent.click(screen.getByText("Read again"));
    await waitFor(() => expect(spy).toHaveBeenCalledTimes(2));
  });
});
