import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { UpcomingMeetings } from "@/lib/types";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: () => undefined }), usePathname: () => "/meetings" }));

let mockResponse: UpcomingMeetings = { meetings: [] };
vi.mock("@/lib/api", () => ({
  getUpcomingMeetings: async () => mockResponse,
}));

import { Upcoming } from "./upcoming";

describe("upcoming meetings calendar connection state", () => {
  it("tells the user honestly when their calendar is blocked instead of claiming no meetings", async () => {
    mockResponse = {
      meetings: [],
      calendar_status: "blocked",
      calendar_note: "Calendar sync does not have permission to read your mailbox yet.",
    };
    render(<Upcoming />);
    expect(await screen.findByText(/Your calendar isn't connected yet/i)).toBeTruthy();
    expect(screen.getByText(/permission to read your mailbox/i)).toBeTruthy();
    expect(screen.queryByText(/No meetings today or in the next two weeks/i)).toBeNull();
  });

  it("shows the normal empty state when the calendar is connected with no meetings", async () => {
    mockResponse = {
      meetings: [],
      calendar_status: "connected",
      calendar_note: null,
    };
    render(<Upcoming />);
    expect(await screen.findByText(/No meetings today or in the next two weeks/i)).toBeTruthy();
  });
});
