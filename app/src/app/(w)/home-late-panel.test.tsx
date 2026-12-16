// Home's late purchase orders are the model's answer (owner 12-09): not asked says so with Ask, and
// only the click asks; the rows are the model's orders with its reason, never "N days · check data".
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn() }),
  usePathname: () => "/",
  useSearchParams: () => new URLSearchParams(""),
}));
const who = vi.hoisted(() => ({ roles: ["purchasing"], owner: false }));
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
  rejectedAvg: false,
  jobs: [] as unknown[],
  late: {} as unknown,
  asked: [] as string[],
  read: [] as string[],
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
      panels: [{ panel: "supplier_lead_time", title: "Supplier lead time", question: "q", status: "not_asked", note: "Not asked yet. Press Ask to have it worked out from the data." }],
      items: [tile("measure_batches_on_hold", "Batches on quality hold"), tile("measure_batches_rejected", "Batches rejected by QC"), tile("measure_batch_reject_rate", "Batch reject rate"), tile("measure_complaints_count", "Complaints")],
      measures: [measure("batches_on_hold", "count"), api.rejectedAvg ? measure("batches_rejected", "days", "avg(lead_days)") : measure("batches_rejected", "count"), measure("batch_reject_rate", "percent"), measure("complaints_count", "count")],
    }),
    getInsight: (id: string) => { api.read.push(id); return id in api.results ? Promise.resolve(api.results[id]) : Promise.reject(new Error(`no ${id}`)); },
    getLateList: () => Promise.resolve(api.late),
    askPanel: (panel: string) => { api.asked.push(panel); return Promise.resolve({ panel, title: "Late purchase orders", question: "q", status: "asking" }); },
    getUpcomingMeetings: () => Promise.resolve({ meetings: [], calendar_status: "connected", calendar_note: null }),
    readPath: () => Promise.reject(new Error("not in this test")),
    prefetchRouteData: () => undefined,
    shouldSkipPrefetch: () => true,
    peekFresh: () => undefined,
    peekSessionFresh: () => undefined,
  };
});

import WHome from "./page";
import { fireEvent } from "@testing-library/react";
import { setSavedUser } from "@/lib/saved";

const answer = (status: string, extra: Record<string, unknown> = {}) => ({ panel: "late_purchase_orders", title: "Late purchase orders", question: "Which are really late?", status, ...extra });
beforeEach(() => {
  window.localStorage.clear();
  setSavedUser("employee:r2");
  api.asked = [];
});
afterEach(() => cleanup());

describe("Home late purchase orders: the model's answer", () => {
  it("not asked: says so, lists nothing, asks nothing until the click, then asks that panel once", async () => {
    api.late = { items: [], total: 0, offset: 0, more: false, next_offset: 0, answer: answer("not_asked", { note: "Not asked yet. Press Ask to have it worked out from the data." }) };
    render(<WHome />);
    const line = await screen.findByTestId("panel-ask-late_purchase_orders");
    expect(line).toHaveTextContent("Worked out from the data when you ask.");
    expect(screen.queryByText(/No purchase orders are late/)).toBeNull();
    expect(api.asked).toEqual([]);
    fireEvent.click(within(line).getByRole("button", { name: "Ask" }));
    await waitFor(() => expect(api.asked).toEqual(["late_purchase_orders"]));
  });

  it("answered: the model's orders with its reason, no days badge read from words, Ask again offered", async () => {
    api.late = {
      items: [{ object_id: "late_purchase_orders:0", label: "PO5680", supplier: "Multi-Mold Plastics", reason: "6 days late · none of 10,752 jugs received", open_url: "/po/PO5680" }],
      total: 1, offset: 0, more: false, next_offset: 1,
      answer: answer("ready", { asked_at: "2026-12-09T15:00:00+00:00" }),
    };
    render(<WHome />);
    const row = await screen.findByText("PO 5680");
    expect(row.closest("a")).toHaveAttribute("href", "/po/PO5680");
    expect(screen.getByText("Multi-Mold Plastics · 6 days late · none of 10,752 jugs received")).toBeTruthy();
    expect(screen.queryByTestId("late-po-days")).toBeNull();
    expect(screen.queryByText(/check data/)).toBeNull();
    const line = screen.getByTestId("panel-ask-late_purchase_orders");
    expect(within(line).getByRole("button", { name: "Ask again" })).toBeTruthy();
  });
});

describe("Home lists that are the model's panels", () => {
  it("an unasked list stays in its place with its own title and Ask, and nothing is read for it", async () => {
    api.late = { items: [], total: 0, offset: 0, more: false, next_offset: 0, answer: answer("not_asked", { note: "Not asked yet." }) };
    api.read = [];
    render(<WHome />);
    const line = await screen.findByTestId("panel-ask-supplier_lead_time");
    expect(line).toHaveTextContent("Worked out from the data when you ask.");
    expect(screen.getByText("Supplier lead time")).toBeTruthy();
    expect(api.read).not.toContain("supplier_lead_time");
    fireEvent.click(within(line).getByRole("button", { name: "Ask" }));
    await waitFor(() => expect(api.asked).toContain("supplier_lead_time"));
  });
});
