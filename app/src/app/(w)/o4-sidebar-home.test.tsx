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
        ops_reader: true,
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

// Assist's queues as the sidebar reads them away from the Assist page: one ready job, a
// conversation with a drafted reply and a to-do (one row), a decision in another conversation
// and a to-do of its own: Needs you lists 4 rows (the old server count said 3: no to-dos)
const mockAssist = vi.hoisted(() => ({
  jobs: [
    { job_id: "j1", text: "Prepare the spring price list", status: "finished", pieces: [{ status: "prepared", decision: null, title: "Price list" }] },
  ],
  items: [
    { item_id: "i1", kind: "reply", thread: "th-1", subject: "Delivery window for the pallets", body: "Tuesday works." },
    { item_id: "i2", kind: "todo", thread: "th-1", subject: "Send the pallet count" },
    { item_id: "i3", kind: "your_call", thread: "th-2", subject: "Approve the new carrier", options: [{ label: "Yes", reply: "Approved." }] },
    { item_id: "i4", kind: "todo", thread: null, subject: "Renew the freight insurance" },
  ],
}));

vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    afterPageReads: () => Promise.resolve(),
    getSidebar: () => Promise.resolve({ home_decisions: 2 }),
    getHomeNeeds: () => Promise.resolve({ items: [] }),
    getAssistJobs: () => Promise.resolve({ status: "ok", reason: "", jobs: mockAssist.jobs }),
    getAutopilotDrafts: () => Promise.resolve({ items: mockAssist.items }),
    getSuggestions: () => Promise.resolve({ items: [] }),
    getActionStates: () => Promise.resolve({ cards: {} }),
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

import { isAllowedInViewAs, publishAssistReady, WShell } from "./shell";
import WHome from "./page";
import { clearSidebarPins, pinToSidebar } from "@/lib/sidebar-pins";
import { clearSavedFor, setSavedUser } from "@/lib/saved";
import { setViewingAs } from "@/lib/view-as";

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

describe("Track O4-FE: Clean 6-item sidebar, sidebar pins, Cmd+K Workspaces, and Home Full week sheet", () => {
  it("keeps the sidebar to the core items (Home, Ask, Assist, Insights, Artifacts, Team, Admin) with no Workspaces group, and renders + unpins sidebar-pins cleanly", async () => {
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
    // Sidebar has zero Workspaces group and exactly the core items
    expect(navEl.querySelector('[data-group="workspaces"]')).toBeNull();
    for (const gone of ["Quotes", "Quality", "Meetings", "Documents", "Records", "Data"]) {
      expect(within(navEl).queryByRole("link", { name: gone })).toBeNull();
    }
    expect(within(navEl).getByRole("link", { name: /^Home/ })).toHaveAttribute("href", "/");
    expect(within(navEl).getByRole("link", { name: "Ask" })).toHaveAttribute("href", "/ask");
    expect(within(navEl).getByRole("link", { name: /^Assist/ })).toHaveAttribute("href", "/assist");
    expect(within(navEl).getByRole("link", { name: "Insights" })).toHaveAttribute("href", "/insights");
    // the library of everything made in Ask: people could not find /artifacts (12-15 walk)
    expect(within(navEl).getByRole("link", { name: "Artifacts" })).toHaveAttribute("href", "/artifacts");
    expect(within(navEl).getByRole("link", { name: "Team" })).toHaveAttribute("href", "/team");
    expect(within(navEl).getByRole("link", { name: "Admin" })).toHaveAttribute("href", "/ops");
    expect(navEl.querySelector('[data-group="people"], [data-group="admin"]')).toBeNull();
    expect(within(navEl).queryByText("People")).toBeNull();

    // Glide pill is mounted cleanly inside the sidebar nav
    expect(navEl.querySelector("[data-lg-glide-pill]")).not.toBeNull();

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

  it("drops Records, Purchasing, Projects, Files and Schedule from the sidebar, positions toasts top-right, and allows a PO's own page in View-As", async () => {
    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );

    const navEl = await screen.findByRole("navigation", { name: "Workbench" });
    for (const gone of ["Records", "Purchasing", "Files", "Schedule", "Projects"]) expect(within(navEl).queryByRole("link", { name: gone })).toBeNull();

    const toastHost = screen.getByTestId("shell-toast-host");
    expect(toastHost.className).toContain("top-4");
    expect(toastHost.className).not.toContain("bottom-6");

    expect(isAllowedInViewAs("/po/100412", null)).toBe(true);
    expect(isAllowedInViewAs("/source", null)).toBe(true);
    expect(isAllowedInViewAs("/assist", "waiting")).toBe(true);
    expect(isAllowedInViewAs("/team", null)).toBe(false);
    expect(isAllowedInViewAs("/ops", null)).toBe(false);
    expect(isAllowedInViewAs("/ask", null)).toBe(false);
    expect(isAllowedInViewAs("/quotes", null)).toBe(false);
  });

  it("keeps Quotes and Team hidden in the sidebar during View-As while keeping Home, Assist, and Insights visible", async () => {
    setViewingAs({ key: "0123456789abcdef0123", name: "Alex" });
    try {
      render(
        <WShell>
          <div>Body</div>
        </WShell>,
      );
      const navEl = await screen.findByRole("navigation", { name: "Workbench" });
      await waitFor(() => {
        expect(within(navEl).queryByRole("link", { name: "Quotes" })).toBeNull();
        expect(within(navEl).queryByRole("link", { name: "Team" })).toBeNull();
      });
      expect(within(navEl).getByRole("link", { name: /^Home/ })).toHaveAttribute("href", "/");
      expect(within(navEl).getByRole("link", { name: /^Assist/ })).toHaveAttribute("href", "/assist");
      expect(within(navEl).getByRole("link", { name: "Insights" })).toHaveAttribute("href", "/insights");
      // the library is the person's own: not offered while viewing as someone
      expect(within(navEl).queryByRole("link", { name: "Artifacts" })).toBeNull();
    } finally {
      setViewingAs(null);
    }
  });

  it("surfaces matching Pages & Workspaces (Quality, Artifacts, Meetings, Quotes) at the top of Cmd+K when searching", async () => {
    Element.prototype.scrollIntoView = () => undefined;
    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );
    const searchBtn = await screen.findByTestId("sidebar-search-trigger");
    await userEvent.click(searchBtn);
    const box = await screen.findByRole("combobox", { name: "Search or ask" });
    await userEvent.type(box, "Quality");
    const pagesGroup = await screen.findByTestId("cmdk-pages-group");
    expect(within(pagesGroup).getByText("Quality Holds & Batches")).toBeInTheDocument();

    await userEvent.clear(box);
    await userEvent.type(box, "Artifacts");
    expect(within(await screen.findByTestId("cmdk-pages-group")).getByText("Artifacts")).toBeInTheDocument();
  });

  it("opens search on a ?find= address (an old Records, Files or Projects link) and drops the param", async () => {
    Element.prototype.scrollIntoView = () => undefined; // cmdk scrolls its selected row into view
    window.history.replaceState(null, "", "/ask?find=COA%20glycerin");
    nav.path = "/ask";
    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );
    const box = await screen.findByRole("combobox", { name: "Search or ask" });
    expect((box as HTMLInputElement).value).toBe("COA glycerin");
    expect(window.location.search).toBe("");
  });

  it("the sidebar's Ask starts a new chat while on Ask, and opens Ask as left from any other page (owner 12-09)", async () => {
    window.history.replaceState(null, "", "/ask?c=abc123");
    nav.path = "/ask";
    nav.search = "c=abc123";
    const { unmount } = render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );
    const nav1 = await screen.findByRole("navigation", { name: "Workbench" });
    expect(within(nav1).getByRole("link", { name: /^Ask$/ })).toHaveAttribute("href", "/ask?new=1");
    unmount();
    nav.path = "/insights";
    nav.search = "";
    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );
    const nav2 = await screen.findByRole("navigation", { name: "Workbench" });
    expect(within(nav2).getByRole("link", { name: /^Ask$/ })).toHaveAttribute("href", "/ask");
  });

  it("does not open search on a plain Ask address", async () => {
    window.history.replaceState(null, "", "/ask");
    nav.path = "/ask";
    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );
    await screen.findByRole("navigation", { name: "Workbench" });
    expect(screen.queryByRole("combobox", { name: "Search or ask" })).toBeNull();
  });

  it("says Assist's Needs you count away from Assist: the same rows the Assist list shows", async () => {
    window.sessionStorage.clear();
    nav.path = "/";
    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );
    expect(await screen.findByTestId("nav-count-assist")).toHaveTextContent("4");
  });

  it("syncs the sidebar Assist badge immediately via publishAssistReady and clears it at 0", async () => {
    window.sessionStorage.clear();
    nav.path = "/assist";
    render(
      <WShell>
        <div>Body</div>
      </WShell>,
    );
    publishAssistReady("", 4);
    await waitFor(() => expect(screen.getByTestId("nav-count-assist")).toHaveTextContent("4"));
    publishAssistReady("", 0);
    await waitFor(() => expect(screen.queryByTestId("nav-count-assist")).toBeNull());
  });

  it("catches async toast undo rejections and surfaces the error in a toast", async () => {
    const { useW } = await import("./shell");
    const { plainError } = await import("@/lib/errors");
    const boom = new Error("Undo timed out");
    const undoErr = vi.fn(() => Promise.reject(boom));
    function Trigger() {
      const { tell } = useW();
      return (
        <button type="button" onClick={() => tell({ text: "Archived item", undo: undoErr })}>
          Trigger toast
        </button>
      );
    }
    render(
      <WShell>
        <Trigger />
      </WShell>,
    );
    await userEvent.click(await screen.findByRole("button", { name: "Trigger toast" }));
    const undoBtn = await screen.findByRole("button", { name: "Undo" });
    await userEvent.click(undoBtn);
    await waitFor(() => expect(undoErr).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId("shell-toast-host")).toHaveTextContent(plainError(boom)));
  });
});
