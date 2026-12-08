// Home after the 12-05 owner walk (DEFECTS 38, 39, 42): a failed draft is a state beside the item,
// never its words; the keyboard keys sit behind "?"; the Schedule strip's late figure is the one
// governed late_orders figure (the same as Pulse), never its own "past due" count.
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/",
  useSearchParams: () => new URLSearchParams(""),
}));
vi.mock("@/components/auth", () => ({
  RequireAuth: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth: () => ({
    state: { status: "signed-in", config: { mode: "local" }, me: { principal: "employee:h5", display_name: "Robin", owner: false, roles: ["production"] } },
    signOut: vi.fn(() => Promise.resolve(true)),
  }),
}));
vi.mock("@/components/desktop-bridge", () => ({ DesktopBridge: () => null }));
vi.mock("@/components/view-as", () => ({ switchTo: vi.fn(), ViewAsBar: () => null }));
vi.mock("@/components/insights/news", () => ({ InsightNewsList: () => null }));
vi.mock("@/components/home/alerts-view", () => ({ AlertsView: () => <div>Alerts</div> }));
vi.mock("@/components/home/late-view", () => ({ LateView: () => <div>Late</div> }));

const api = vi.hoisted(() => ({ requestDraft: vi.fn(), needs: [] as unknown[], meta: {} as Record<string, unknown>, schedule: null as unknown, scheduleFails: false }));
const need = (over: Record<string, unknown>) => ({
  id: "matter:f1", kind: "task", source: "teams", source_label: "Teams", title: "Get Ricardo to expand the data access",
  line: "You said you would ask Ricardo for read access to the new mailbox", person: null, basis_at: "2026-12-04T17:00:00Z",
  state: "open", still_open: false, draft_ready: false, action: "do", action_label: "Do", href: "/assist", matter_id: "f".repeat(24),
  to: [], plan_status: "failed", ...over,
});

vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    afterPageReads: () => Promise.resolve(),
    getSidebar: () => Promise.resolve({ home_decisions: 1, assist_ready: 0 }),
    getHomeNeeds: () => Promise.resolve({ items: api.needs, ...api.meta }),
    getAssistJobs: () => Promise.resolve({ status: "ok", reason: "", jobs: [] }),
    getAutopilotDrafts: () => Promise.resolve({ items: [] }),
    getOpsAlarms: () => Promise.resolve({ configured: false, open: [], checks: [] }),
    getInsights: () => Promise.resolve({ items: [], measures: [] }),
    getLateList: () => Promise.resolve({ items: [], total: 0 }),
    getUpcomingMeetings: () => Promise.resolve({ meetings: [], calendar_status: "connected", calendar_note: null }),
    requestDraft: (id: string) => api.requestDraft(id),
    readPath: (path: string) => {
      if (path.startsWith("/api/schedule/overview")) return api.scheduleFails ? Promise.reject(new Error("down")) : Promise.resolve(api.schedule);
      return Promise.reject(new Error(`unexpected ${path}`));
    },
    prefetchRouteData: () => undefined,
    shouldSkipPrefetch: () => true,
    peekFresh: () => undefined,
    peekSessionFresh: () => undefined,
  };
});

import WHome from "./page";
import { setSavedUser } from "@/lib/saved";

beforeEach(() => {
  window.localStorage.clear();
  setSavedUser("employee:h5");
  api.requestDraft.mockReset().mockResolvedValue({ status: "working" });
  api.needs = [need({})];
  api.meta = {};
  api.schedule = { throughput: { production: { open_batches: 228, active_holds: 1 } }, open_backlog: { past_required_date_count: 73, late_active_count: 48, open_orders_count: 579 }, blocker_summary: { total_blockers: 108 } };
  api.scheduleFails = false;
});
afterEach(cleanup);

/** The person added the production schedule to their Home (a module they choose; owner 12-08). */
function withSchedule() {
  window.localStorage.setItem("workbench.home.v2:employee:h5", JSON.stringify({ v: 2, density: "comfortable", tilesReasoned: true, mods: [{ key: "sched", type: "schedule", size: "xl" }, { key: "needs", type: "needs", size: "l" }] }));
}

describe("Home, 12-05 owner walk", () => {
  it("a failed draft keeps the item's own words, says no draft yet, and asks again on Try again", async () => {
    render(<WHome />);
    const section = await screen.findByRole("region", { name: /Needs/ });
    await within(section).findByText("Get Ricardo to expand the data access");
    expect(section).toHaveTextContent("You said you would ask Ricardo for read access to the new mailbox");
    expect(section).not.toHaveTextContent("Could not prepare a draft");
    const failed = within(section).getByTestId("need-draft-failed");
    expect(failed).toHaveTextContent("No draft yet");
    fireEvent.click(within(failed).getByTestId("need-draft-again"));
    await waitFor(() => expect(api.requestDraft).toHaveBeenCalledWith("f".repeat(24)));
    await waitFor(() => expect(within(section).getByTestId("need-draft-failed")).toHaveTextContent("Drafting again"));
  });

  it("an item whose draft did not fail shows no failure state", async () => {
    api.needs = [need({ plan_status: "drafted", draft_ready: true })];
    render(<WHome />);
    const section = await screen.findByRole("region", { name: /Needs/ });
    await within(section).findByText(/Get Ricardo/);
    expect(within(section).queryByTestId("need-draft-failed")).toBeNull();
  });

  it("counts every current item the server sent: a late order and a quality hold are not hidden, and a stale reason is said as the server words it", async () => {
    api.needs = [
      need({ id: "late:po1", kind: "late_po", source: "pos", title: "PO4837", object_type: "PurchaseOrder", days_late: 258, plan_status: null, matter_id: null }),
      need({ id: "alert:h1", kind: "alert", source: "alerts", title: "BC-26280B", object_type: "Batch", plan_status: null, matter_id: null }),
    ];
    api.meta = { status: "partial", why: "Open work was last refreshed 5 Dec, 8:56 p.m. ET; matters opened or closed since then are not in this list yet." };
    render(<WHome />);
    const section = await screen.findByRole("region", { name: /Needs/ });
    await within(section).findByText("PO4837");
    expect(within(section).getByText(/BC-26280B/)).toBeTruthy();
    expect(section).toHaveTextContent("2 open");
    expect(section).not.toHaveTextContent("0 open");
    const note = within(section).getByTestId("needs-partial-note");
    expect(note).toHaveTextContent("Open work was last refreshed 5 Dec, 8:56 p.m. ET");
    expect(note).not.toHaveTextContent("still loading");
  });

  it("counts a task on a batch once in the header though it sits in two groups", async () => {
    api.needs = [need({ id: "matter:b1", title: "Release the batch", object_type: "Batch", plan_status: null, matter_id: null })];
    render(<WHome />);
    const section = await screen.findByRole("region", { name: /Needs/ });
    await within(section).findAllByText(/Release the batch/);
    expect(within(section).getAllByText(/Release the batch/)).toHaveLength(2);
    expect(section).toHaveTextContent("1 open");
    expect(section).not.toHaveTextContent("2 open");
  });

  it("shows no checks-loading note when the list is complete", async () => {
    api.meta = { status: "ok" };
    render(<WHome />);
    const section = await screen.findByRole("region", { name: /Needs/ });
    await within(section).findByText(/Get Ricardo/);
    expect(within(section).queryByTestId("needs-partial-note")).toBeNull();
  });

  it("keeps the keyboard keys behind ?, never a standing strip", async () => {
    render(<WHome />);
    const section = await screen.findByRole("region", { name: /Needs/ });
    await within(section).findByText(/Get Ricardo/);
    expect(within(section).queryByTestId("needs-keys")).toBeNull();
    fireEvent.click(within(section).getByTestId("needs-keys-toggle"));
    expect(within(section).getByTestId("needs-keys")).toHaveTextContent("hand to Assist");
    fireEvent.click(within(section).getByTestId("needs-keys-toggle"));
    expect(within(section).queryByTestId("needs-keys")).toBeNull();
  });

  it("a work role never puts the Schedule strip on Home; the person adds it", async () => {
    render(<WHome />);
    await screen.findByRole("region", { name: /Needs/ });
    expect(screen.queryByTestId("home-schedule-banner")).toBeNull();
  });

  it("the Schedule strip's late figure is the governed late_orders count, the same as Pulse", async () => {
    withSchedule();
    render(<WHome />);
    const strip = await screen.findByTestId("home-schedule-banner");
    await waitFor(() => expect(strip).toHaveTextContent("48 late sales orders"));
    expect(strip).not.toHaveTextContent("73");
    expect(strip).not.toHaveTextContent("past due");
  });

  it("the Schedule strip says when it could not be read, never a placeholder standing for figures", async () => {
    api.scheduleFails = true;
    withSchedule();
    render(<WHome />);
    const strip = await screen.findByTestId("home-schedule-banner");
    await waitFor(() => expect(strip).toHaveTextContent("Not available now"));
  });

  it("a strip whose late figure was not read shows no late figure rather than another count", async () => {
    api.schedule = { open_backlog: { past_required_date_count: 73, late_active_count: null } };
    withSchedule();
    render(<WHome />);
    const strip = await screen.findByTestId("home-schedule-banner");
    await waitFor(() => expect(strip).not.toHaveTextContent("Reading"));
    expect(strip).not.toHaveTextContent("73");
    expect(strip).not.toHaveTextContent("late sales orders");
  });
});
