import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { Brief } from "@/lib/types";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => undefined }), usePathname: () => "/meetings" }));
vi.mock("@/lib/api", () => ({
  getUpcomingMeetings: async () => ({ meetings: [] }),
  getWeeklyReview: async (): Promise<Brief> => ({
    kind: "weekly", title: "Weekly review", as_of: "2026-11-21", basis: "From the records.", parties: [], possible_parties: [], subject_sources: [], gaps: [],
    sections: [
      { key: "late_pos", title: "Late purchase orders (open now)", state: "unread", note: "Still reading the late purchase orders; open the review again in a moment.", rows: [], figures: [], more: 0 },
      { key: "complaints", title: "Customer complaints", state: "empty", rows: [], figures: [], more: 0 },
      { key: "cash", title: "Cash position", state: "unread", rows: [], figures: [], more: 0 },
      { key: "ap", title: "Payables", state: "blocked", rows: [], figures: [], more: 0 },
    ],
  }) as unknown as Brief,
}));

import { WeeklyReview } from "./weekly";

describe("weekly review", () => {
  it("a section still being read says so under its title, never 'nothing this week'", async () => {
    render(<WeeklyReview />);
    const late = await screen.findByTestId("brief-section-late_pos");
    expect(within(late).getByText(/Still reading the late purchase orders/)).toBeTruthy();
    expect(screen.getByTestId("weekly-quiet").textContent).not.toMatch(/late purchase orders/i);
  });

  it("cash and payables that could not be read are named as not read, never counted as quiet (11-22 audit)", async () => {
    render(<WeeklyReview />);
    await screen.findByTestId("brief-section-late_pos");
    const quiet = screen.getAllByTestId("weekly-quiet").map((n) => n.textContent).join(" ");
    expect(quiet).toMatch(/customer complaints/i);
    expect(quiet).not.toMatch(/cash|payables/i);
    const unread = screen.getAllByTestId("weekly-unread").map((n) => n.textContent).join(" ");
    expect(unread).toMatch(/cash position/);
    expect(unread).toMatch(/payables/);
  });

  it("renders a single section count badge without duplicating the agenda number", async () => {
    const api = await import("@/lib/api");
    vi.spyOn(api, "getWeeklyReview").mockResolvedValueOnce({
      kind: "weekly", title: "Weekly review", as_of: "2026-11-25", basis: "From the records.", parties: [], possible_parties: [], subject_sources: [], gaps: [],
      sections: [
        {
          key: "figures",
          title: "Figures",
          state: "shown",
          rows: [],
          figures: [{ label: "Invoiced (CAD)", value: "122597.47", previous: "261092.68", delta: "-138495.21", unit: "money", currency: "CAD" }],
          more: 0,
        },
        {
          key: "late_pos",
          title: "Late purchase orders (open now)",
          state: "shown",
          rows: [{ label: "PO 106001", who: "DSM", detail: "153 days late", sources: [] }],
          figures: [],
          more: 0,
        },
      ],
    } as unknown as Brief);
    render(<WeeklyReview />);
    const late = await screen.findByTestId("brief-section-late_pos");
    const heading = within(late).getByRole("heading", { level: 3 });
    expect(heading.textContent).toBe("Late purchase orders (open now)1");
    expect(within(heading).getByTestId("section-count")).toHaveTextContent("1");
    expect(screen.getByTestId("brief-figure").textContent).toContain("$122,597.47CAD");
  });

  it("shows clean Updated date, moves 0/0 alert_flow to quiet, and excludes finance_marked sections and restricted figures", async () => {
    const api = await import("@/lib/api");
    vi.spyOn(api, "getWeeklyReview").mockResolvedValueOnce({
      kind: "weekly", title: "Weekly review", as_of: "2026-11-30", stored_at: "2026-11-30T12:00:00Z",
      basis: "From the records.", parties: [], possible_parties: [], subject_sources: [], gaps: [],
      sections: [
        {
          key: "figures", title: "This week", state: "shown", rows: [], more: 0,
          figures: [
            { label: "Orders booked", value: "89", previous: "73", delta: "+16", unit: "records" },
            { label: "Invoiced (CAD)", value: null, unit: "money", currency: "CAD", note: "not readable for you" },
          ],
        },
        {
          key: "alert_flow", title: "Alerts opened and closed", state: "shown", rows: [], more: 0,
          figures: [
            { label: "Alerts opened", value: "0", unit: "records" },
            { label: "Alerts closed", value: "0", unit: "records" },
          ],
        },
        { key: "cash", title: "Cash, AR and AP aging", state: "finance_marked", note: "Finance-marked", rows: [], figures: [], more: 0 },
        { key: "margin", title: "Margin movers", state: "finance_marked", note: "Finance-marked", rows: [], figures: [], more: 0 },
      ],
    } as unknown as Brief);
    render(<WeeklyReview />);
    await screen.findByTestId("weekly-figures");
    expect(screen.getByText(/Updated 30 Nov 2026/)).toBeTruthy();
    expect(screen.queryByText(/kept/i)).toBeNull();
    // 0/0 alert_flow does not render as a card; moves to quiet line
    expect(screen.queryByTestId("brief-section-alert_flow")).toBeNull();
    const quiet = screen.getByTestId("weekly-quiet").textContent ?? "";
    expect(quiet).toMatch(/alerts opened and closed/i);
    // finance_marked sections are neither cards nor claimed as "nothing this week"
    expect(screen.queryByTestId("brief-section-cash")).toBeNull();
    expect(screen.queryByTestId("brief-section-margin")).toBeNull();
    expect(quiet).not.toMatch(/cash|margin/i);
    // restricted figure is not rendered as a "Not read" card
    expect(screen.queryByText(/Not read/i)).toBeNull();
  });
});
