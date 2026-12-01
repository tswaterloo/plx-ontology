import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const nav = { path: "/", search: "" };

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => nav.path,
  useSearchParams: () => new URLSearchParams(nav.search),
}));

vi.mock("@/components/auth", () => ({
  RequireAuth: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth: () => ({
    state: {
      status: "signed-in",
      config: { mode: "local" },
      me: {
        principal: "employee:o4",
        display_name: "Alex",
        owner: true,
        roles: ["owner", "purchasing"],
      },
    },
    signOut: vi.fn(() => Promise.resolve(true)),
  }),
}));

vi.mock("@/components/desktop-bridge", () => ({ DesktopBridge: () => null }));
vi.mock("@/components/feedback-dialog", () => ({
  FeedbackProvider: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useFeedbackDialog: () => ({ open: vi.fn() }),
}));
vi.mock("@/components/view-as", () => ({ switchTo: vi.fn(), ViewAsBar: () => null }));
vi.mock("@/components/insights/news", () => ({ InsightNewsList: () => null }));
vi.mock("@/components/home/alerts-view", () => ({ AlertsView: () => <div>Alerts</div> }));
vi.mock("@/components/home/late-view", () => ({ LateView: () => <div>Late</div> }));

const mockMeetingsState = vi.hoisted(() => ({
  meetings: [] as Array<{
    start: string;
    end?: string;
    object: { type: string; object_id: string; label: string };
    location?: string;
    attendees?: Array<{ name: string; address?: string }>;
    organizer?: { name: string };
    recurring?: boolean;
  }>,
  calendar_status: "connected" as string | null,
  calendar_note: null as string | null,
}));

vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    afterPageReads: () => Promise.resolve(),
    getSidebar: () => Promise.resolve({ home_decisions: 2, assist_ready: 1 }),
    getHomeNeeds: () => Promise.resolve({ items: [] }),
    getAssistJobs: () => Promise.resolve({ status: "ok", reason: "", jobs: [] }),
    getAutopilotDrafts: () => Promise.resolve({ items: [] }),
    getOpsAlarms: () => Promise.resolve({ configured: false, open: [], checks: [] }),
    getInsights: () => Promise.resolve({ items: [], measures: [] }),
    getLateList: () => Promise.resolve({ items: [], total: 0 }),
    getUpcomingMeetings: () =>
      Promise.resolve({
        meetings: mockMeetingsState.meetings,
        calendar_status: mockMeetingsState.calendar_status,
        calendar_note: mockMeetingsState.calendar_note,
      }),
    getMe: () => Promise.resolve({ principal: "employee:o4", display_name: "Alex", owner: true, roles: ["owner"] }),
    prefetchRouteData: () => undefined,
    shouldSkipPrefetch: () => true,
    peekFresh: () => undefined,
    peekSessionFresh: () => undefined,
  };
});

import { WShell } from "./shell";
import WHome from "./page";
import { clearSidebarPins, pinToSidebar } from "@/lib/sidebar-pins";
import { clearSavedFor, setSavedUser } from "@/lib/saved";

beforeEach(() => {
  window.localStorage.clear();
  setSavedUser("employee:o4");
  nav.path = "/";
  nav.search = "";
  const inTwoHours = new Date(Date.now() + 2 * 3600_000).toISOString();
  const inTwoDays = new Date(Date.now() + 48 * 3600_000).toISOString();
  mockMeetingsState.meetings = [
    {
      start: inTwoHours,
      object: { type: "CalendarEvent", object_id: "mtg-1", label: "Weekly Purchasing Sync" },
      location: "Microsoft Teams Meeting",
      attendees: [{ name: "Sam" }, { name: "Alex" }],
    },
    {
      start: inTwoDays,
      object: { type: "CalendarEvent", object_id: "mtg-2", label: "Q4 Supplier Review" },
      location: "Boardroom A",
      attendees: [{ name: "Jordan" }],
    },
  ];
  mockMeetingsState.calendar_status = "not_synced";
  mockMeetingsState.calendar_note = "Your Outlook calendar isn't synced yet.";
});

afterEach(() => {
  cleanup();
  clearSidebarPins("employee:o4");
  clearSavedFor("employee:o4");
});

describe("Track O4-FE: Sidebar meetings fold, sidebar pins, and Home Full week sheet + Weekly review", () => {
  it("omits Meetings from the sidebar while keeping Team, and renders + unpins sidebar-pins cleanly", async () => {
    pinToSidebar(
      {
        id: "workflow:wf_late_po",
        label: "Late PO Escalation",
        href: "/assist?tab=workflows&workflow=wf_late_po",
        kind: "workflow",
      },
      "employee:o4",
    );

    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );

    const navEl = await screen.findByRole("navigation", { name: "Workbench" });
    expect(within(navEl).queryByRole("link", { name: "Meetings" })).toBeNull();
    expect(within(navEl).queryByRole("link", { name: "Documents" })).toBeNull();
    expect(within(navEl).getByRole("link", { name: "Team" })).toHaveAttribute("href", "/team");

    const searchBtn = within(navEl).getByTestId("sidebar-search-trigger");
    expect(searchBtn).toHaveTextContent("Search orders, suppliers, files...");
    expect(searchBtn).toHaveTextContent("⌘K");
    expect(searchBtn).toHaveAttribute("title", "Search orders, suppliers, files... (⌘K)");

    const pinnedGroup = await screen.findByTestId("nav-pinned");
    const pinnedLink = within(pinnedGroup).getByRole("link", { name: "Late PO Escalation" });
    expect(pinnedLink).toHaveAttribute("href", "/assist?tab=workflows&workflow=wf_late_po");
    expect(pinnedLink).toHaveAttribute("data-pin-kind", "workflow");

    const unpinBtn = within(pinnedGroup).getByRole("button", { name: "Unpin Late PO Escalation" });
    await userEvent.click(unpinBtn);
    await waitFor(() => expect(screen.queryByTestId("nav-pinned")).toBeNull());
  });

  it("shows Weekly review in Home's top bar and Upcoming card footer, and opens the Full week Sheet with calendar sync banner & Open in Ask", async () => {
    render(
      <WShell>
        <WHome />
      </WShell>,
    );

    // 1. Weekly review promoted in Home top action bar
    const topWeekly = await screen.findByTestId("home-weekly-review-link");
    expect(topWeekly).toHaveAttribute("href", "/meetings?view=weekly");

    // 2. Weekly review link also in Upcoming card footer
    const cardWeekly = await screen.findByTestId("today-weekly-review-link");
    expect(cardWeekly).toHaveAttribute("href", "/meetings?view=weekly");

    // 3. Full week button replaces the old "Meetings" card header link and opens the unified right-hand Sheet
    const fullWeekBtn = await screen.findByTestId("today-full-week-btn");
    await userEvent.click(fullWeekBtn);

    const sheetBody = await screen.findByTestId("full-week-sheet-body");
    expect(within(sheetBody).getByText("Weekly Purchasing Sync")).toBeInTheDocument();
    expect(within(sheetBody).getByText("Q4 Supplier Review")).toBeInTheDocument();

    // Honest calendar sync banner displayed when calendar is not synced
    const banner = within(sheetBody).getByTestId("full-week-calendar-banner");
    expect(banner.textContent).toContain("Your Outlook calendar isn't synced yet.");

    // Each meeting has an Open in Ask prep trigger
    const askTriggers = within(sheetBody).getAllByTestId("full-week-open-ask");
    expect(askTriggers.length).toBeGreaterThanOrEqual(2);
    expect(askTriggers[0]).toHaveAttribute("href", "/ask?port=1");

    // Sheet footer also links directly to Weekly review
    expect(screen.getByTestId("full-week-weekly-review")).toHaveAttribute("href", "/meetings?view=weekly");
  });
});
