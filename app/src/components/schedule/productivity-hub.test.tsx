import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mockPush = vi.fn();
const mockReadPath = vi.fn();
const mockPortToAsk = vi.fn((_input: unknown) => ({ id: "port-schedule-1" }));

vi.mock("next/navigation", () => ({
  useRouter: () => ({ push: mockPush }),
}));

vi.mock("@/lib/api", () => ({
  readPath: (path: string) => mockReadPath(path),
}));

vi.mock("@/lib/ask-port", () => ({
  portToAsk: (input: unknown) => mockPortToAsk(input),
  askPortHref: (id: string) => `/ask?port=${id}`,
}));

import { ProductivityHub, type ScheduleOverviewResponse } from "./productivity-hub";

function makeOverview(overrides?: Partial<ScheduleOverviewResponse>): ScheduleOverviewResponse {
  return {
    as_of: "2026-12-02",
    mc_goals_url: "https://mc.plxcustomer.io/goals",
    throughput: {
      window_days: 7,
      tasks: {
        closed_7d: 42,
        closed_prior_7d: 31,
        opened_7d: 38,
        opened_prior_7d: 35,
        mc_closed_7d: 36,
        mc_closed_prior_7d: 26,
        mc_opened_7d: 33,
        mc_opened_prior_7d: 30,
        planner_closed_7d: 6,
        planner_closed_prior_7d: 5,
        planner_opened_7d: 5,
        planner_opened_prior_7d: 5,
        note: null,
      },
      sales_orders: {
        closed_7d: 18,
        closed_prior_7d: 14,
        opened_7d: 21,
        opened_prior_7d: 19,
        note: null,
      },
      production: {
        open_batches: 24,
        active_holds: 6,
        by_status: { Allocated: 18, Committed: 6 },
        note: null,
        stale_unmade_batches: 40,
        older_holds: 2,
      },
      progress: {
        batches_made_7d: 23,
        batches_made_prior_7d: 13,
        runs_done_7d: 27,
        runs_done_prior_7d: 22,
        orders_shipped_7d: 62,
        orders_shipped_prior_7d: 65,
        shipments_7d: 68,
        shipments_prior_7d: 70,
        receipts_7d: 24,
        receipts_prior_7d: 20,
        note: null,
      },
    },
    open_backlog: {
      open_orders_count: 85,
      live_orders_count: 72,
      stale_orders_count: 4,
      nothing_outstanding_count: 9,
      past_required_date_count: 11,
      missing_required_date_count: 34,
      usd_amount: "48500.00",
      usd_order_count: 20,
      cad_amount: "31200.00",
      cad_order_count: 52,
      other_currency_order_count: 0,
      missing_value_or_currency_count: 4,
      functional_currency: "CAD",
      functional_cad_amount: "91825.00",
      applied_usd_to_cad_rate: "1.250000",
      fx_rate_as_of: "2026-12-01",
      fx_rate_source: "Sage sales_invoices exchange_rate",
      missing_fx_rate_order_count: 0,
      note: null,
      to_ship_count: 76,
      active_count: 40,
      late_active_count: 7,
      late_left_out: [{ parameter: "not_live", says: "open on the books but not live", n: 46 }],
      due_soon_count: 3,
      undated_active_count: 12,
      undated_reason: "34 have a required date equal to the order day in the source, an entry default, so it is not used as a ship date.",
    },
    blocker_summary: {
      total_blockers: 3,
      by_category: {
        material_po: 1,
        waiting_on_people: 1,
        overdue_task: 0,
        late_order: 1,
      },
      oldest_blocker_days: 14,
      median_wait_days: 12.0,
      matters_measured: true,
      matters_note: null,
      stale_blockers: 251,
      stale_by_category: { overdue_task: 251 },
      production_blockers: 3,
      stale_after_days: 60,
      production_departments: ["Production", "QA/QC"],
    },
    blockers: [
      {
        blocker_id: "po:PO-88412",
        category: "material_po",
        severity: "high",
        title: "PO-88412 · Harbor Botanicals Supply",
        record_label: "PO-88412",
        handle: "bc://demo/purchaseOrders/PO-88412",
        open_url: "/po/PO-88412",
        external_url: "https://www.plxcustomer.io/mrp/purchase-orders?q=PO-88412",
        external_label: "Open in Portal",
        system: "Business Central",
        age_days: 14,
        due_date: "2026-11-18",
        owner_name: "Alex Chen",
        owner_department: "Purchasing",
        area: "Purchasing",
        kind: "late_po",
        state: "late",
        why: "Past supplier promised date 2026-11-18 by 14d",
        value: "22400.00",
        currency: "USD",
      },
      {
        blocker_id: "matter:m-wait-101",
        category: "waiting_on_people",
        severity: "high",
        title: "Waiting for revised carrier ETA",
        record_label: "Wait",
        handle: "graph-mail://demo/msg-101",
        open_url: "/source?handle=graph-mail%3A%2F%2Fdemo%2Fmsg-101",
        external_url: null,
        external_label: null,
        system: "Email",
        age_days: 12,
        due_date: null,
        owner_name: "Alex Chen",
        owner_department: "Purchasing",
        area: "Purchasing",
        kind: "wait",
        state: "open",
        why: "Waiting 12d on Harbor Botanicals Supply",
        value: null,
        currency: null,
      },
      {
        blocker_id: "so:SO-91001",
        category: "late_order",
        severity: "high",
        title: "SO-91001 · Summit Retail Group",
        record_label: "SO-91001",
        handle: "api://public.order_entry/91001",
        open_url: "/order/SO-91001",
        external_url: "https://www.plxcustomer.io/mrp/sales-orders?q=SO-91001",
        external_label: "Open in Portal",
        system: "Portal",
        age_days: 10,
        due_date: "2026-11-22",
        owner_name: "Taylor Brooks",
        owner_department: "Customer Service",
        area: "Customer Service",
        kind: "late_sales_order",
        state: "live",
        why: "Past required date 2026-11-22 by 10d",
        value: "48500.00",
        currency: "USD",
      },
    ],
    areas: [
      {
        area_id: "department:purchasing",
        area_name: "Purchasing",
        area_kind: "department",
        closed_7d: 9,
        opened_7d: 7,
        open_blockers: 2,
        oldest_blocker_days: 14,
        median_wait_days: 13.0,
        open_url: null,
        note: null,
      },
      {
        area_id: "mc_project:PRJ-LINE-SCALE",
        area_name: "Production Scheduling",
        area_kind: "mc_project",
        closed_7d: 14,
        opened_7d: 11,
        open_blockers: 1,
        oldest_blocker_days: 7,
        median_wait_days: 7.0,
        open_url: "https://mc.plxcustomer.io",
        note: null,
      },
    ],
    data_notes: ["Excluded 1 test purchase order."],
    total: 3,
    limit: 50,
    offset: 0,
    has_more: false,
    group: "active",
    run_summary: {
      week_start: "2026-11-30",
      week_end: "2026-12-06",
      next_week_end: "2026-12-13",
      this_week: 2,
      this_week_done: 1,
      this_week_ready: 0,
      this_week_waiting: 0,
      this_week_blocked: 1,
      this_week_unchecked: 0,
      next_week: 1,
      behind: 0,
      materials_recorded: 1,
      materials_runs: 2,
      note: "Material lines are recorded for 1 of 2 fill and pack runs still to make.",
      replanned: 5,
      older_unmade: 9,
    },
    runs: [
      {
        run_id: "ao:AO-26335C",
        kind: "fill_pack",
        code: "AO-26335C",
        product: "Hydra Blu 50ml",
        scheduled_date: "2026-12-04",
        week: "this",
        status: "Committed",
        made: false,
        verdict: "blocked",
        verdict_label: "Made, QC has not released it",
        checks: [
          { key: "bulk", state: "ok", label: "Bulk BC-26320E made 2026-11-27" },
          { key: "qc", state: "blocked", label: "Made, QC has not released it" },
          { key: "materials", state: "wait", label: "4 of 6 material lines have a lot assigned" },
        ],
        batch_code: "BC-26320E",
        handle: "api://public.app_manufacturing_order/x",
        open_url: "/source?handle=api%3A%2F%2Fpublic.app_manufacturing_order%2Fx",
      },
      {
        run_id: "ao:AO-26336A",
        kind: "fill_pack",
        code: "AO-26336A",
        product: "Night Cream 30ml",
        scheduled_date: "2026-12-01",
        week: "this",
        status: "Realized",
        made: true,
        verdict: "done",
        verdict_label: "Made",
        checks: [],
        open_url: "/source?handle=a",
      },
      {
        run_id: "batch:BC-26341A",
        kind: "bulk",
        code: "BC-26341A",
        scheduled_date: "2026-12-08",
        week: "next",
        status: "Allocated",
        made: false,
        verdict: "unchecked",
        verdict_label: "Raw material lines not recorded for batches",
        checks: [{ key: "materials", state: "unknown", label: "Raw material lines not recorded for batches" }],
        open_url: "/source?handle=b",
      },
    ],
    qc_holds: [
      {
        batch_code: "BC-26280B",
        product: "Jelly Drops",
        made_date: "2026-10-21",
        days_waiting: 42,
        stale: false,
        waiting_runs: [],
        blocked_orders: ["OR1000152905 Three Ships"],
        open_url: "/source?handle=c",
      },
      {
        batch_code: "BC-24339F",
        product: "Old Shampoo",
        made_date: "2024-12-20",
        days_waiting: 712,
        stale: true,
        waiting_runs: [],
        open_url: "/source?handle=d",
      },
    ],
    orders: [
      {
        order_number: "W1000005540",
        customer: "Hollyburn Country Club",
        risk: "late",
        required_date: "2026-11-20",
        days: 12,
        last_activity: "2026-11-20",
        stale: false,
        value: "2965.00",
        currency: "CAD",
        salesperson: "Sales rep SB",
        why: "Required 2026-11-20, 12d ago; last activity 2026-11-20",
        handle: "api://sage.oe_order_header/x",
        open_url: "/order/W1000005540",
        external_url: "https://www.plxcustomer.io/mrp/sales-orders?q=W1000005540",
      },
      {
        order_number: "OR-OLD",
        customer: "Dormant Co",
        risk: "late",
        required_date: "2022-07-01",
        days: 1615,
        stale: true,
        why: "Required 2022-07-01, 1615d ago",
        open_url: "/order/OR-OLD",
      },
      {
        order_number: "OR1000154571",
        customer: "Biophora",
        risk: "undated",
        order_date: "2026-12-01",
        days: 1,
        stale: false,
        why: "No ship date in Sage; ordered 2026-12-01, 1d ago",
        open_url: "/order/OR1000154571",
      },
    ],
    orders_total: 3,
    inbound: {
      open_pos: 2,
      late: 1,
      due_in_window: 0,
      no_date: 1,
      no_date_active: 1,
      received_7d: 1,
      pos: [
        {
          po_number: "PO-1182",
          supplier: "Northline Packaging",
          order_date: "2026-10-01",
          expected_date: "2026-11-20",
          expected_basis: "supplier promised",
          days_to_expected: -12,
          late: true,
          stale: false,
          purchaser: "Ross",
          open_url: "/po/PO-1182",
        },
        {
          po_number: "PO-1190",
          supplier: "Harbor Botanicals Supply",
          order_date: "2026-11-27",
          late: false,
          stale: false,
          open_url: "/po/PO-1190",
        },
      ],
      receipts: [
        {
          receipt_number: "RC-1",
          received_date: "2026-12-01",
          supplier: "Northline Packaging",
          po_number: "PO-1170",
          system: "FileMaker",
          open_url: "/source?handle=e",
        },
      ],
      note: "1 of 2 open purchase orders state no supplier promised or requested date.",
    },
    ...overrides,
  };
}

beforeEach(() => {
  mockPush.mockReset();
  mockReadPath.mockReset();
  mockPortToAsk.mockClear();
});

afterEach(() => {
  cleanup();
});

describe("ProductivityHub (Jesse's Progress, Blockers & Productivity Hub)", () => {
  it("renders measured KPI strip, Vince currency order, missing-date callout, blockers, and team table", async () => {
    mockReadPath.mockResolvedValue(makeOverview());
    render(<ProductivityHub />);

    await waitFor(() => expect(screen.getByTestId("kpi-throughput")).toBeTruthy());

    // Throughput card
    // Throughput is production progress, never Planner/MC task counts.
    const tp = screen.getByTestId("kpi-throughput");
    expect(tp.textContent).toContain("27fill and pack runs made");
    expect(tp.textContent).toContain("The 7 days before: 22");
    expect(tp.textContent).toContain("Bulk batches made23 vs 13");
    expect(tp.textContent).toContain("Orders shipped62 vs 65");
    expect(tp.textContent).not.toContain("tasks");
    const runsCard = screen.getByTestId("kpi-runs");
    expect(runsCard.textContent).toContain("Batches planned, not made24");
    expect(runsCard.textContent).toContain("Made, waiting on QC release6");

    // Orders past due + explicit missing required date count
    const dueCard = screen.getByTestId("kpi-orders-due");
    expect(dueCard.textContent).toContain("7past their required date, 3 due in two weeks");
    // what the late-orders measure leaves out, in its own words (as Home's card says it)
    expect(dueCard.textContent).toContain("Not counted here: 46 open on the books but not live");
    expect(dueCard.textContent).toContain("76 open with goods to ship");
    expect(dueCard.textContent).toContain("9 more orders open in Sage with nothing left to ship");
    expect(screen.getByTestId("missing-required-date-note").textContent).toContain("Active orders with no ship date12");

    // Vince's currency display order: USD | CAD | Functional CAD + real Sage FX rate
    const fxCard = screen.getByTestId("kpi-backlog-fx");
    const fxText = fxCard.textContent || "";
    const usdPos = fxText.indexOf("USD $48,500.00");
    const cadPos = fxText.indexOf("CAD $31,200.00");
    const funcPos = fxText.indexOf("CAD $91,825.00");
    expect(usdPos).toBeGreaterThan(-1);
    expect(cadPos).toBeGreaterThan(usdPos);
    expect(funcPos).toBeGreaterThan(cadPos);
    expect(fxText).toContain("1 USD = 1.2500 CAD");

    // MC Goals link
    const mcLink = screen.getByTestId("mc-goals-link");
    expect(mcLink).toHaveAttribute("href", "https://mc.plxcustomer.io/goals");

    // Blocker triage rows with Open Record & Ask / Unblock
    const poRow = screen.getByTestId("blocker-row-po:PO-88412");
    expect(within(poRow).getByRole("link", { name: /Open Record/i })).toHaveAttribute("href", "/po/PO-88412");
    expect(poRow.textContent).toContain("Past supplier promised date 2026-11-18 by 14d");

    // Forbidden copy guard: zero vendor / verified / trusted / bg-gradient-
    const rootText = screen.getByTestId("schedule-productivity-hub").textContent || "";
    expect(rootText.toLowerCase()).not.toContain("vendor");
    expect(rootText.toLowerCase()).not.toContain("verified");
    expect(rootText.toLowerCase()).not.toContain("trusted");
    expect(document.body.innerHTML).not.toContain("bg-gradient-");
  });

  it("filters by blocker category tab and triggers Ask / Unblock handoff", async () => {
    const user = userEvent.setup();
    mockReadPath.mockResolvedValue(makeOverview());
    render(<ProductivityHub />);

    await waitFor(() => expect(screen.getByTestId("blocker-row-po:PO-88412")).toBeTruthy());

    await user.click(screen.getByRole("tab", { name: /Material \/ PO/i }));
    await waitFor(() =>
      expect(mockReadPath).toHaveBeenCalledWith(
        expect.stringContaining("category=material_po"),
      ),
    );

    const poRow = screen.getByTestId("blocker-row-po:PO-88412");
    await user.click(within(poRow).getByRole("button", { name: /Ask \/ Unblock/i }));
    expect(mockPortToAsk).toHaveBeenCalledTimes(1);
    expect(mockPush).toHaveBeenCalledWith("/ask?port=port-schedule-1");
  });

  it("honestly displays 'Not measured' when FX rate or metrics are unavailable", async () => {
    const base = makeOverview();
    mockReadPath.mockResolvedValue(
      makeOverview({
        open_backlog: {
          ...base.open_backlog,
          functional_cad_amount: null,
          applied_usd_to_cad_rate: null,
          fx_rate_as_of: null,
          fx_rate_source: "not measured",
          missing_fx_rate_order_count: 20,
        },
        blocker_summary: {
          ...base.blocker_summary,
          matters_measured: false,
          matters_note: "not measured",
        },
      }),
    );
    render(<ProductivityHub />);

    await waitFor(() => expect(screen.getByTestId("kpi-backlog-fx")).toBeTruthy());
    expect(screen.getByTestId("kpi-backlog-fx").textContent).toContain("FX rate: not measured");
    expect(screen.getByTestId("kpi-backlog-fx").textContent).toContain("20 missing FX rate");
    expect(screen.getByTestId("kpi-blockers").textContent).toContain("not measured");
  });

  it("hides misleading FX rate footer when order dollar totals are restricted to Finance/Exec", async () => {
    const base = makeOverview();
    mockReadPath.mockResolvedValue(
      makeOverview({
        open_backlog: {
          ...base.open_backlog,
          open_orders_count: 579,
          usd_order_count: 0,
          cad_order_count: 0,
          usd_amount: "0.00",
          cad_amount: "0.00",
          functional_cad_amount: null,
          applied_usd_to_cad_rate: null,
          fx_rate_as_of: null,
          missing_value_or_currency_count: 391,
          missing_fx_rate_order_count: 0,
        },
      }),
    );
    render(<ProductivityHub />);

    await waitFor(() => expect(screen.getByTestId("backlog-finance-restricted")).toBeTruthy());
    const fxCard = screen.getByTestId("kpi-backlog-fx").textContent || "";
    expect(fxCard).toContain("579 open orders tracked");
    expect(fxCard).not.toContain("FX rate: not measured");
    expect(fxCard).not.toContain("391 unvalued");
  });

  it("answers the production questions: runs with readiness, late orders, QC holds blocking orders, inbound", async () => {
    mockReadPath.mockResolvedValue(makeOverview());
    render(<ProductivityHub />);
    await waitFor(() => expect(screen.getByTestId("schedule-runs")).toBeTruthy());

    const run = screen.getByTestId("run-row-AO-26335C");
    expect(run.textContent).toContain("Blocked");
    expect(run.textContent).toContain("QC: Made, QC has not released it");
    expect(run.textContent).toContain("Materials: 4 of 6 material lines have a lot assigned");
    expect(within(run).getByRole("link", { name: /Open record/i })).toHaveAttribute(
      "href",
      "/source?handle=api%3A%2F%2Fpublic.app_manufacturing_order%2Fx",
    );
    expect(screen.queryByTestId("run-row-BC-26341A")).toBeNull();
    const user = userEvent.setup();
    await user.click(within(screen.getByTestId("schedule-runs")).getByRole("tab", { name: /Next week/i }));
    expect(screen.getByTestId("run-row-BC-26341A").textContent).toContain("Bulk batch");
    expect(screen.getByTestId("schedule-runs").textContent).toContain("Not listed: 5 runs dated before this week");

    // Late orders: active ones listed, the stale one behind a toggle.
    const orders = screen.getByTestId("schedule-orders");
    expect(within(orders).getByTestId("order-row-W1000005540").textContent).toContain("Hollyburn Country Club");
    expect(within(orders).queryByTestId("order-row-OR-OLD")).toBeNull();
    await user.click(within(orders).getByRole("button", { name: /Show 1 order not live, left out of the late count/i }));
    expect(within(orders).getByTestId("order-row-OR-OLD")).toBeTruthy();
    await user.click(within(orders).getByRole("tab", { name: /No ship date/i }));
    expect(orders.textContent).toContain("Why no ship date: 34 have a required date equal to the order day");
    expect(within(orders).getByTestId("order-row-OR1000154571")).toBeTruthy();

    const holds = screen.getByTestId("schedule-qc-holds");
    expect(within(holds).getByTestId("qc-hold-BC-26280B").textContent).toContain("Holding order OR1000152905 Three Ships");
    expect(within(holds).queryByTestId("qc-hold-BC-24339F")).toBeNull();
    expect(holds.textContent).toContain("Show 2 older holds");

    const inbound = screen.getByTestId("schedule-inbound");
    expect(within(inbound).getByTestId("inbound-po-PO-1182").textContent).toContain("Was expected");
    expect(within(within(inbound).getByTestId("inbound-po-PO-1182")).getByRole("link")).toHaveAttribute("href", "/po/PO-1182");
    expect(inbound.textContent).toContain("Received in the last 7 days");

    const rootText = screen.getByTestId("schedule-productivity-hub").textContent || "";
    expect(rootText).not.toMatch(/\(s\)|\u2026|!/);
  });

  it("keeps stale items in a collapsed group that loads the stale list on open", async () => {
    mockReadPath.mockImplementation(async (path: string) =>
      path.includes("group=stale")
        ? makeOverview({
            group: "stale",
            total: 1,
            blockers: [
              {
                blocker_id: "planner:seo",
                category: "overdue_task",
                severity: "critical",
                title: "On Page SEO Improvements",
                record_label: "Marketing",
                open_url: "/source?handle=planner",
                system: "Planner",
                age_days: 2011,
                why: "Planner task past due date 2021-05-01",
                stale: true,
              },
            ],
          })
        : makeOverview(),
    );
    render(<ProductivityHub />);
    await waitFor(() => expect(screen.getByTestId("stale-group")).toBeTruthy());
    expect(screen.queryByTestId("stale-row-planner:seo")).toBeNull();
    expect(screen.queryByTestId("blocker-row-planner:seo")).toBeNull();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Stale, maybe close \(251\)/i }));
    await waitFor(() => expect(screen.getByTestId("stale-row-planner:seo")).toBeTruthy());
    expect(mockReadPath).toHaveBeenCalledWith(expect.stringContaining("group=stale"));
    expect(screen.getByTestId("stale-group").textContent).toContain("250 older waiting matters are counted in Assist");
  });

  it("hands a run to Ask with its readiness as the question", async () => {
    mockReadPath.mockResolvedValue(makeOverview());
    render(<ProductivityHub />);
    await waitFor(() => expect(screen.getByTestId("run-row-AO-26335C")).toBeTruthy());
    const user = userEvent.setup();
    await user.click(within(screen.getByTestId("run-row-AO-26335C")).getByRole("button", { name: /Ask/i }));
    expect(mockPortToAsk).toHaveBeenCalledTimes(1);
    const input = mockPortToAsk.mock.calls[0][0] as { prefillPrompt: string; objectId?: string };
    expect(input.prefillPrompt).toContain("Is run AO-26335C (Hydra Blu 50ml), scheduled 2026-12-04, ready to go?");
    expect(input.objectId).toBe("api://public.app_manufacturing_order/x");
    expect(mockPush).toHaveBeenCalledWith("/ask?port=port-schedule-1");
  });
});
