// Home, 12-05 owner walk round 2 (DEFECTS 67-69): a by-month count with nothing in its window
// reads 0 with its month, never an empty "–" card; a card that reads nothing is not shown; what a
// figure leaves out is one quiet line with its words on hover; the Assist card is a short title and
// one action per item.
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/",
  useSearchParams: () => new URLSearchParams(""),
}));
const who = vi.hoisted(() => ({ roles: ["quality"], owner: false }));
vi.mock("@/components/auth", () => ({
  RequireAuth: ({ children }: { children: React.ReactNode }) => <>{children}</>,
  useAuth: () => ({
    state: { status: "signed-in", config: { mode: "local" }, me: { principal: "employee:r2", display_name: "Sam", owner: who.owner, roles: who.roles } },
    signOut: vi.fn(() => Promise.resolve(true)),
  }),
}));
vi.mock("@/components/desktop-bridge", () => ({ DesktopBridge: () => null }));
vi.mock("@/components/view-as", () => ({ switchTo: vi.fn(), ViewAsBar: () => null }));
vi.mock("@/components/insights/news", () => ({ InsightNewsList: () => null }));
vi.mock("@/components/home/alerts-view", () => ({ AlertsView: () => <div>Alerts</div> }));
vi.mock("@/components/home/late-view", () => ({ LateView: () => <div>Late</div> }));

const tile = (id: string, title: string) => ({ id, title, group: "Measures: Quality", measure: { id: id.replace(/^measure_/, "") } });
const measure = (id: string, unit: string, value = "count(DISTINCT handle)") => ({ id, name: id, unit, value, definition: "", owner: "Quality", version: "v1", defined_on: "2026-12-01" });
const api = vi.hoisted(() => ({
  results: {} as Record<string, unknown>,
  meetings: vi.fn(async () => ({ meetings: [], calendar_status: "connected", calendar_note: null })),
  rejectedAvg: false,
  jobs: [] as unknown[],
}));

vi.mock("@/lib/api", async (orig) => {
  const actual = await orig<typeof import("@/lib/api")>();
  return {
    ...actual,
    afterPageReads: () => Promise.resolve(),
    getSidebar: () => Promise.resolve({ home_decisions: 0, assist_ready: 0 }),
    getHomeNeeds: () => Promise.resolve({ items: [] }),
    getAssistJobs: () => Promise.resolve({ status: "ok", reason: "", jobs: api.jobs }),
    getAutopilotDrafts: () => Promise.resolve({ items: [] }),
    getOpsAlarms: () => Promise.resolve({ configured: false, open: [], checks: [] }),
    getInsights: () => Promise.resolve({
      items: [tile("measure_batches_on_hold", "Batches on quality hold"), tile("measure_batches_rejected", "Batches rejected by QC"), tile("measure_batch_reject_rate", "Batch reject rate"), tile("measure_complaints_count", "Complaints")],
      measures: [measure("batches_on_hold", "count"), api.rejectedAvg ? measure("batches_rejected", "days", "avg(lead_days)") : measure("batches_rejected", "count"), measure("batch_reject_rate", "percent"), measure("complaints_count", "count")],
    }),
    getInsight: (id: string) => (id in api.results ? Promise.resolve(api.results[id]) : Promise.reject(new Error(`no ${id}`))),
    getLateList: () => Promise.resolve({ items: [], total: 0 }),
    getUpcomingMeetings: api.meetings,
    readPath: () => Promise.reject(new Error("not in this test")),
    prefetchRouteData: () => undefined,
    shouldSkipPrefetch: () => true,
    peekFresh: () => undefined,
    peekSessionFresh: () => undefined,
  };
});

import WHome from "./page";
import { setSavedUser } from "@/lib/saved";

const asOf = "2026-12-05T05:23:40+00:00";
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-05T15:00:00Z"));
  window.localStorage.clear();
  setSavedUser("employee:r2");
  who.roles = ["quality"]; who.owner = false;
  api.jobs = [];
  api.rejectedAvg = false;
  api.results = {
    // the live reads of 12-05: one hold, 15 old holds left out; no rejected batch in the window
    measure_batches_on_hold: { columns: ["value", "row_count", "unread_cells"], rows: [["1", "1", "0"]], as_of: asOf,
      excluded: [{ parameter: "held_over_a_year", says: "batches made over a year ago and still marked On-Hold (holds the old systems never cleared)", n: 15, value: "15", why: null }] },
    measure_batches_rejected: { columns: ["month", "value", "row_count", "unread_cells"], rows: [], as_of: asOf, excluded: [] },
    measure_batch_reject_rate: { columns: ["value"], rows: [["0"]], as_of: asOf },
    measure_complaints_count: { columns: ["value"], rows: [["4"]], as_of: asOf },
  };
});
afterEach(() => { cleanup(); vi.useRealTimers(); });

const card = async (title: string) => {
  const t = await screen.findByText(title, { selector: ".kpi-title" });
  return t.closest(".kpi") as HTMLElement;
};

it("loads the full calendar for the week sheet and meeting handoff to Ask", async () => {
  api.meetings.mockClear();
  render(<WHome />);
  await waitFor(() => expect(api.meetings).toHaveBeenCalledWith(expect.any(AbortSignal)));
});

describe("Home KPI cards, round 2", () => {
  it("a by-month count with nothing in its window reads 0 for November and 0 so far in December", async () => {
    render(<WHome />);
    const c = await card("Batches rejected by QC");
    await waitFor(() => expect(c.querySelector(".kpi-num")?.textContent).toBe("0"));
    expect(c).toHaveTextContent("November");
    expect(within(c).getByTestId("kpi-parts")).toHaveTextContent("December so far 0");
  });

  it("what a figure leaves out is one quiet line, its words on hover", async () => {
    render(<WHome />);
    const c = await card("Batches on quality hold");
    const note = await within(c).findByTestId("kpi-note");
    expect(note).toHaveTextContent(/^15 not counted$/);
    expect(note.getAttribute("title")).toBe("Not counted here: 15 batches made over a year ago and still marked On-Hold (holds the old systems never cleared)");
  });

  it("a card whose read says nothing is not shown as an empty card; another metric takes its place", async () => {
    // a by-month money measure read with no row has no currency to say 0 in: it reads nothing
    api.results.measure_batches_rejected = { columns: ["month", "revenue_currency", "value"], rows: [], as_of: asOf };
    render(<WHome />);
    await screen.findByText("Batches on quality hold", { selector: ".kpi-title" });
    await waitFor(() => expect(screen.queryByText("Batches rejected by QC", { selector: ".kpi-title" })).toBeNull());
    for (const n of document.querySelectorAll(".kpi .kpi-num")) expect(n.textContent).not.toBe("–");
  });
});

describe("an averaged measure read with no row (review of c0c6ad1f17)", () => {
  it("never reads 0: the card is replaced or hidden, and a quiet line says a card has no data", async () => {
    // e.g. receipt_lead_time (avg(lead_days)) when nothing was received: there is no average, not 0
    api.rejectedAvg = true;
    render(<WHome />);
    await screen.findByText("Batches on quality hold", { selector: ".kpi-title" });
    await waitFor(() => expect(screen.queryByText("Batches rejected by QC", { selector: ".kpi-title" })).toBeNull());
    for (const n of document.querySelectorAll(".kpi .kpi-num")) expect(n.textContent).not.toBe("0");
    const note = await screen.findByTestId("home-kpi-hidden-note");
    expect(note).toHaveTextContent(/^1 card (hidden|replaced): no data to show$/);
    expect(note.getAttribute("title")).toContain("Batches rejected by QC");
  });

  it("a count read with no row still reads 0, and nothing is said hidden", async () => {
    render(<WHome />);
    const t = await screen.findByText("Batches rejected by QC", { selector: ".kpi-title" });
    await waitFor(() => expect(t.closest(".kpi")?.querySelector(".kpi-num")?.textContent).toBe("0"));
    expect(screen.queryByTestId("home-kpi-hidden-note")).toBeNull();
  });
});

describe("Home Assist card, round 2", () => {
  const piece = (n: number, title: string) => ({ n, title, status: "prepared", planned_records: [], proposals: [] });
  const job = (id: string, text: string, pieces: unknown[]) => ({ job_id: id, text, status: "finished", requested_at: "2026-12-04T19:37:00Z", pieces, checklist: [] });

  it("shows a short title per item and one action; the count only when more than one waits", async () => {
    who.roles = ["owner"]; who.owner = true;
    api.jobs = [
      job("j1", "Reply to Mara Quill: Mara thanks Jonas and asks whether she should shorten her requests, since she only sends the figures to review first.", [piece(1, "Teams reply to Mara on requests")]),
      job("j2", "Confirm with Alex Rowan: Alex says the monthly storage invoice is higher than planned and they need a better way to track it.", [piece(1, "Bill summary"), piece(2, "Sign-in answer"), piece(3, "Pilot mailboxes"), piece(4, "Technician")]),
    ];
    render(<WHome />);
    const rows = await screen.findAllByTestId("assist-mod-row");
    expect(rows).toHaveLength(2);
    expect(rows[0]).toHaveTextContent(/^Teams reply to Mara on requestsReview$/);
    expect(rows[0].getAttribute("title")).toContain("shorten her requests");
    expect(rows[1]).toHaveTextContent("4 pieces to approve");
    for (const r of rows) {
      expect(r).not.toHaveTextContent("ready to approve");
      expect(within(r).getAllByText(/^Review$/)).toHaveLength(1);
    }
  });
});
