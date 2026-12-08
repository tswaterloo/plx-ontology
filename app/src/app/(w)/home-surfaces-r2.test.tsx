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
const face = (id: string, question: string, o: Record<string, unknown> = {}) => ({ id, kind: "default", question, group: "Quality", place: "both", status: "new", text: null, charts: [], as_of: null, asked_at: null, note: null, changed: null, ...o });
const api = vi.hoisted(() => ({
  board: { tiles: [] as ReturnType<typeof face>[], groups: [] as string[], note: null, suggested_note: null as string | null, shared_decided: true },
  seen: [] as string[][],
  results: {} as Record<string, unknown>,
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
    getTiles: () => Promise.resolve(api.board),
    tilesSeen: (ids: string[]) => { api.seen.push(ids); return Promise.resolve({ wanted: 0 }); },
    openTile: () => Promise.resolve({ ...api.board.tiles[0], working: { queries: [{ about: "batches", query: "SELECT handle FROM batches WHERE status = 'On-Hold'", records: 1 }], queries_more: 0, figures: [], reasoning: [], untraced: [], sources: [{ source: "view:batches", label: "batches", version: "v2" }], definitions: [] } }),
    getUpcomingMeetings: () => Promise.resolve({ meetings: [], calendar_status: "connected", calendar_note: null }),
    readPath: () => Promise.reject(new Error("not in this test")),
    prefetchRouteData: () => undefined,
    shouldSkipPrefetch: () => true,
    peekFresh: () => undefined,
    peekSessionFresh: () => undefined,
  };
});

import WHome from "./page";
import { reloadTiles } from "@/components/tiles/tiles";
import { setSavedUser } from "@/lib/saved";

const asOf = "2026-12-05T05:23:40+00:00";
beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-12-05T15:00:00Z"));
  window.localStorage.clear();
  setSavedUser("employee:r2");
  who.roles = ["quality"]; who.owner = false;
  api.jobs = [];
  api.seen = [];
  api.board = {
    tiles: [
      face("d-p_0123456789ab", "Which batches are on hold right now, and why?", { kind: "suggested", group: null, status: "ready", text: "One batch is on hold: BC-1 waits on a retest.", as_of: asOf, asked_at: 1764946000, changed: { why: "data", moved: ["batches"], before_text: "Two batches were on hold.", before_as_of: asOf } }),
      face("d-p_ba9876543210", "What have customers and suppliers complained about recently, and is anything getting worse?", { kind: "suggested", group: null, status: "asking" }),
      face("d-revenue", "What was our revenue last month, and how does it compare to the month before?"),
      face("t0123456789abcdef", "Which of my lots ship this week?", { kind: "mine", group: null, place: "home" }),
    ],
    groups: ["Quality"], note: null, suggested_note: null, shared_decided: true,
  };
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

describe("Home tiles are saved questions answered from the data (owner 12-08: no formulas as truth)", () => {
  it("shows the questions suggested from the reader's own work (never a department's set) with their pinned answers and as-of, and no measure card", async () => {
    render(<WHome />);
    const tiles = await screen.findAllByTestId("tile");
    // the catalogue's default (revenue) is not on Home: only the reader's suggested and own questions
    expect(tiles.map((t) => t.getAttribute("data-tile"))).toEqual(["d-p_0123456789ab", "d-p_ba9876543210", "t0123456789abcdef"]);
    const held = tiles[0];
    expect(held).toHaveTextContent("Which batches are on hold right now, and why?");
    expect(within(held).getByTestId("tile-answer")).toHaveTextContent("One batch is on hold");
    expect(within(held).getByTestId("tile-as-of")).toHaveTextContent(/^Data as of /);
    expect(within(held).getByTestId("tile-changed")).toHaveTextContent("Updated because batches changed");
    expect(within(tiles[1]).getByTestId("tile-working")).toHaveTextContent("Being worked out");
    expect(document.querySelector(".kpi")).toBeNull();
    await waitFor(() => expect(api.seen.flat()).toContain("d-p_0123456789ab"));
  });

  it("opens how an answer was worked out: what it read and the data it depends on", async () => {
    render(<WHome />);
    const tiles = await screen.findAllByTestId("tile");
    within(tiles[0]).getByTestId("tile-how").click();
    const how = await screen.findByTestId("tile-working-detail");
    expect(how).toHaveTextContent("SELECT handle FROM batches WHERE status = 'On-Hold'");
    expect(how).toHaveTextContent("It is worked out again when any of these change: batches.");
    expect(how).toHaveTextContent("Two batches were on hold");
  });

  it("says why nothing is suggested for a reader whose work is not noted yet, whatever their role", async () => {
    who.roles = ["purchasing"];
    api.board = { ...api.board, tiles: api.board.tiles.filter((t) => t.kind !== "suggested"),
      suggested_note: "No questions are suggested for you yet: they come from what the Workbench has noted about your work, and nothing is noted yet." };
    await reloadTiles();   // the board is kept per module: read this test's own
    render(<WHome />);
    expect(await screen.findByTestId("home-tiles-suggested-note")).toHaveTextContent("nothing is noted yet");
    const tiles = await screen.findAllByTestId("tile");
    expect(tiles.map((t) => t.getAttribute("data-tile"))).toEqual(["t0123456789abcdef"]);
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
