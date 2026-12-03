import { describe, expect, it } from "vitest";
import { clean, fitLayout, insightRowHref, kpiDeltas, monthFigure, NEEDS_ORDER, presetFor, presetLayout, viewAsHomeMods } from "./home-modules";
import { leftOutLines } from "@/lib/left-out";
import { isDecision, isPricingAlert } from "../_core/data";
import type { HomeNeedItem } from "@/lib/types";

describe("home-modules presets and department defaults", () => {
  it("excludes customers ordering less from non-sales defaults (exec, finance, purchasing, quality, production)", () => {
    expect(NEEDS_ORDER.purchasing).not.toContain("customers");
    expect(NEEDS_ORDER.quality).not.toContain("customers");
    expect(NEEDS_ORDER.production).not.toContain("customers");
    expect(NEEDS_ORDER.exec).not.toContain("customers");
    expect(NEEDS_ORDER.finance).not.toContain("customers");
    expect(NEEDS_ORDER.sales).toContain("customers");
  });

  it("maps accounting/finance roles to finance before sales and never defaults unknown non-owners to exec", () => {
    expect(presetFor(["Accounting"], false)).toBe("finance");
    expect(presetFor(["Accounts Payable Clerk"], false)).toBe("finance");
    expect(presetFor(["Inside Account Manager"], false)).toBe("sales");
    expect(presetFor(["QA/QC Technician"], false)).toBe("quality");
    expect(presetFor(["Junior Formulations Chemist"], false)).toBe("quality");
    expect(presetFor(["Warehouse Associate"], false)).toBe("production");
    expect(presetFor(["Maintenance Technician"], false)).toBe("production");
    expect(presetFor(["Sourcing and Procurement Coordinator"], false)).toBe("purchasing");
    expect(presetFor([], false)).toBe("production");
    expect(presetFor([], true)).toBe("exec");
  });

  it("grants exec preset with finance/sales KPIs to executive, full-read, and finance-access leaders even when not owner", () => {
    expect(presetFor(["CEO"], false)).toBe("exec");
    expect(presetFor(["Executive"], false)).toBe("exec");
    expect(presetFor(["IT"], false, { accessLabel: "Viewing with full-read access" })).toBe("exec");
    expect(presetFor([], false, { canReadFinance: true })).toBe("exec");
    expect(presetFor([], false, { fullRead: true })).toBe("exec");
    expect(presetFor([], false, { teamLeader: true })).toBe("exec");
    // Operational non-leader roles keep their operational preset
    expect(presetFor(["Sourcing and Procurement Coordinator"], false, { canReadFinance: false })).toBe("purchasing");
  });

  it("viewAsHomeMods renders the executive KPI strip when the viewed reader's scoped catalog includes finance metrics, and hides finance KPIs otherwise", () => {
    const execCatalog = [
      { id: "measure_revenue" },
      { id: "measure_gross_margin" },
      { id: "measure_orders_booked" },
      { id: "measure_receivables_overdue_net" },
      { id: "receivables_to_chase" },
      { id: "customers_waiting" },
    ];
    const execMods = viewAsHomeMods(execCatalog, presetLayout("production").mods);
    expect(execMods.filter((m) => m.type === "kpi").map((m) => m.insight)).toEqual([
      "measure_revenue",
      "measure_gross_margin",
      "measure_orders_booked",
    ]);
    expect(execMods.filter((m) => m.type === "insight").map((m) => m.insight)).toEqual([
      "receivables_to_chase",
      "customers_waiting",
    ]);

    const buyerCatalog = [{ id: "measure_purchases_ordered" }, { id: "supplier_lead_time" }];
    const buyerMods = viewAsHomeMods(buyerCatalog, presetLayout("exec").mods);
    expect(buyerMods.filter((m) => m.type === "kpi")).toEqual([]);
    expect(buyerMods.filter((m) => m.type === "insight")).toEqual([]);
    expect(buyerMods.some((m) => m.type === "needs")).toBe(true);
  });

  it("non-finance operational presets do not start with finance-marked KPIs", () => {
    for (const preset of ["production", "quality"] as const) {
      const layout = presetLayout(preset);
      const kpis = layout.mods.filter((m) => m.type === "kpi").map((m) => m.insight);
      expect(kpis).not.toContain("measure_revenue");
      expect(kpis).not.toContain("measure_gross_margin");
      expect(kpis).not.toContain("measure_receivables_overdue_net");
    }
  });
});

describe("Needs you: decisions are people's asks; pricing alerts are not (walk 12-01: 'Decisions' held 72 pricing alerts)", () => {
  const item = (o: Partial<HomeNeedItem>) => ({ id: Math.random().toString(36), kind: "alert", title: "x", ...o }) as HomeNeedItem;
  it("counts only replies and tasks as decisions; pricing alerts and holds are not", () => {
    const items = [
      item({ kind: "reply" }),
      item({ kind: "task" }),
      item({ kind: "alert", object_type: "Customer", alert_kind: "price_below_typical" }),
      item({ kind: "alert", object_type: "Batch" }),
      item({ kind: "waiting" }),
    ];
    expect(items.filter(isDecision)).toHaveLength(2);
    expect(items.filter(isPricingAlert)).toHaveLength(1);
  });

  it("owner 12-02: pricing alerts are not asks: no desk lists a Pricing section, and a layout saved with one loses it", () => {
    for (const p of ["exec", "sales", "finance", "purchasing", "quality", "production"] as const) expect(NEEDS_ORDER[p] as string[]).not.toContain("pricing");
    const saved = { v: 2, preset: "exec", density: "comfortable", pricingSplit: true, asksOnly: true, pricingBack: true, mods: [{ key: "n", type: "needs", size: "l", sections: ["decisions", "waiting", "pricing"] }] };
    expect(clean(saved, presetLayout("exec")).mods[0].sections).toEqual(["decisions", "waiting"]);
  });

  it("owner 12-02: the company-wide Home lists overdue receivables and, beside them, the customers waiting on us; a layout that lost the waiting list gets it back once", () => {
    const lists = presetLayout("exec").mods.filter((m) => m.type === "insight").map((m) => m.insight);
    expect(lists).toEqual(["receivables_to_chase", "customers_waiting"]);
    const saved = { v: 2, preset: "exec", density: "comfortable", pricingSplit: true, asksOnly: true, pricingBack: true, mods: [{ key: "list", type: "insight", size: "l", insight: "receivables_to_chase" }] };
    const once = clean(saved, presetLayout("exec"));
    expect(once.mods.map((m) => m.insight)).toEqual(["receivables_to_chase", "customers_waiting"]);
    const removed = { ...once, mods: once.mods.filter((m) => m.insight !== "customers_waiting") };
    expect(clean(removed, presetLayout("exec")).mods.map((m) => m.insight)).toEqual(["receivables_to_chase"]);
  });
});

describe("KPI change badges (walk 12-01: '+29%' was CAD only while USD fell 29%)", () => {
  it("shows one change per currency, each saying what it compares with", () => {
    const d = kpiDeltas({
      currency: "CAD", running: false, delta: ((821661 - 637051) / 637051) * 100,
      prev: { period: "October", value: 637051 },
      others: [{ currency: "USD", value: 490965, prev: { period: "October", value: 688513 } }],
    });
    expect(d.map((x) => [x.cur, Math.round(x.pct), x.vs])).toEqual([["CAD", 29, "vs October"], ["USD", -29, "vs October"]]);
  });
  it("a single-currency card shows no currency tag; a running month shows no change", () => {
    expect(kpiDeltas({ currency: "CAD", running: false, delta: 5, prev: { period: "October", value: 1 }, others: [] })).toEqual([{ pct: 5, cur: null, vs: "vs October" }]);
    expect(kpiDeltas({ currency: "CAD", running: true, delta: 5, prev: { period: "October", value: 1 }, others: [] })).toEqual([]);
  });
});

describe("a by-month card shows ONE month for every currency (12-02 walk: CA$821,661 for November beside US$21,409 for 1 day of December, 'USD -96%')", () => {
  // the live measure_revenue rows on 2026-12-01 (sums by month and currency, net of tax)
  const rows = [
    { currency: "CAD", month: "2026-10-01", value: 637051.47 }, { currency: "USD", month: "2026-10-01", value: 688513.34 },
    { currency: "CAD", month: "2026-11-01", value: 821661.03 }, { currency: "USD", month: "2026-11-01", value: 490964.95 },
    { currency: "USD", month: "2026-12-01", value: 21409.2 },
  ];
  it("while December runs, the card is November in both currencies against October, and December is said as so far", () => {
    const f = monthFigure(rows, "2026-12-01")!;
    expect(f.month).toBe("2026-11-01");
    expect(f.running).toBe(false);
    expect([f.currency, f.value, f.prev?.value]).toEqual(["CAD", 821661.03, 637051.47]);
    expect(f.others).toEqual([{ currency: "USD", value: 490964.95, prev: { month: "2026-10-01", value: 688513.34 } }]);
    expect(f.sofar).toEqual({ month: "2026-12-01", parts: [{ currency: "CAD", value: 0 }, { currency: "USD", value: 21409.2 }] });
    expect(f.series).toEqual([637051.47, 821661.03]);
  });
  it("after the month closes the latest month is shown; a currency with no rows that month shows 0, never an older month", () => {
    const f = monthFigure(rows, "2027-01-01")!;
    expect(f.month).toBe("2026-12-01");
    expect([f.currency, f.value]).toEqual(["USD", 21409.2]);
    expect(f.others).toEqual([{ currency: "CAD", value: 0, prev: { month: "2026-11-01", value: 821661.03 } }]);
    expect(f.sofar).toBeNull();
  });
  it("a measure with only the running month says so far and has no month before", () => {
    const f = monthFigure([{ currency: "", month: "2026-12-01", value: 9 }], "2026-12-01")!;
    expect([f.running, f.value, f.prev, f.sofar]).toEqual([true, 9, null, null]);
  });
});

describe("viewAsHomeMods department preset inference", () => {
  it("picks production KPIs for a scheduler without finance measures and exec KPIs for finance/exec readers", () => {
    const execFallback = presetLayout("exec").mods;
    const prodMods = viewAsHomeMods(
      [
        { id: "stock_vs_open_orders" },
        { id: "measure_batches_produced" },
        { id: "measure_stock_on_hand" },
        { id: "measure_open_orders" },
      ],
      execFallback,
    );
    expect(prodMods.some((m) => m.type === "kpi" && m.insight === "measure_batches_produced")).toBe(true);
    expect(prodMods.some((m) => m.insight === "measure_revenue")).toBe(false);

    const buyMods = viewAsHomeMods(
      [
        { id: "supplier_lead_time" },
        { id: "measure_purchases_ordered" },
        { id: "measure_purchase_orders_placed" },
      ],
      execFallback,
    );
    expect(buyMods.some((m) => m.type === "kpi" && m.insight === "measure_purchases_ordered")).toBe(true);
    expect(buyMods.some((m) => m.insight === "measure_revenue")).toBe(false);

    const execMods = viewAsHomeMods(
      [{ id: "measure_revenue" }, { id: "measure_gross_margin" }],
      execFallback,
    );
    expect(execMods.some((m) => m.type === "kpi" && m.insight === "measure_revenue")).toBe(true);
  });
});

describe("fitLayout: Home's start learned from the person's work", () => {
  it("takes the server's measures as cards in order, three on top and the rest in the pulse", () => {
    const l = fitLayout({ basis: "work", measures: ["measure_late_purchase_orders", "measure_po_count_and_value_by_supplier", "measure_purchases_ordered", "measure_purchase_orders_placed"] }, "sales");
    expect(l?.mods.filter((m) => m.type === "kpi").map((m) => m.insight)).toEqual(["measure_late_purchase_orders", "measure_po_count_and_value_by_supplier", "measure_purchases_ordered"]);
    expect(l?.mods.find((m) => m.type === "pulse")?.metrics).toEqual(["measure_purchase_orders_placed"]);
    // no list panels or department sections from the org chart's department
    expect(l?.mods.some((m) => m.type === "insight" || m.type === "late")).toBe(false);
    expect(l?.mods.find((m) => m.type === "needs")?.sections).toEqual(["decisions", "waiting"]);
  });
  it("keeps the company view for the company basis", () => {
    expect(fitLayout({ basis: "company" }, "production")?.mods).toEqual(presetLayout("exec").mods.map((m) => ({ ...m, key: m.key })));
  });
  it("gives no start without measured work (the org-chart start stands)", () => {
    expect(fitLayout({ basis: "none", measures: [] }, "sales")).toBeNull();
    expect(fitLayout({ basis: "unread" }, "sales")).toBeNull();
    expect(fitLayout(null, "sales")).toBeNull();
  });
  it("a saved layout from the fitted start passes clean unchanged (Customize keeps it)", () => {
    const l = fitLayout({ basis: "work", measures: ["measure_batches_on_hold"] }, "quality")!;
    expect(clean(JSON.parse(JSON.stringify(l)), presetLayout("quality")).mods).toEqual(l.mods);
  });
});

describe("leftOutLines: what a measure leaves out, said the same on every page", () => {
  it("says each exclusion with its count, says an unread count, and drops empty ones", () => {
    expect(leftOutLines([
      { parameter: "not_live", says: "open on the books but not live.", n: 46 },
      { parameter: "forms", says: "order-entry forms", n: 0 },
      { parameter: "x", says: "something", n: null },
    ])).toEqual(["Not counted here: 46 open on the books but not live", "Not counted here (count not read): something"]);
    expect(leftOutLines(undefined)).toEqual([]);
  });
});

describe("insightRowHref: Home list rows open customer/supplier pages cleanly", () => {
  it("opens customer account page by handle for Customers waiting and Overdue receivables rows", () => {
    const cols = ["customer", "threads_waiting", "oldest_days", "latest_ask", "customer_code", "customer_handle", "customer_chain"];
    const row = ["Dandylion Pet INC", 13, 12.4, "Need ETA", "DLION01", "bc://production/co/customers/1d5af4a8@v1", null];
    expect(insightRowHref(cols, row, "customer", "Dandylion Pet INC", "Customers waiting on us")).toBe(
      "/account?kind=customer&h=" + encodeURIComponent("bc://production/co/customers/1d5af4a8@v1"),
    );
  });

  it("opens chain page when a Customers waiting row rolls up a customer chain", () => {
    const cols = ["customer", "threads_waiting", "customer_code", "customer_handle", "customer_chain"];
    const row = ["Terrible Herbst", 12, "TERR01", "bc://production/co/customers/abc@v1", "Terrible Herbst"];
    expect(insightRowHref(cols, row, "customer", "Terrible Herbst", "Customers waiting on us")).toBe(
      "/account?kind=chain&chain=" + encodeURIComponent("Terrible Herbst"),
    );
  });

  it("falls back to /customer/<code> or safe name, avoiding 404 on names containing slashes", () => {
    expect(insightRowHref(["customer", "customer_code"], ["Miracle 10/Clinic", "MIRA01"], "customer", "Miracle 10/Clinic", "Customers waiting on us")).toBe(
      "/customer/MIRA01",
    );
    expect(insightRowHref(["customer"], ["Dandylion Pet INC"], "customer", "Dandylion Pet INC", "Customers waiting on us")).toBe(
      "/customer/Dandylion%20Pet%20INC",
    );
    expect(insightRowHref(["customer"], ["Miracle 10/Clinic"], "customer", "Miracle 10/Clinic", "Customers waiting on us")).toContain("/ask?q=");
  });

  it("opens supplier page for supplier lists and Ask for topic lists", () => {
    expect(insightRowHref(["supplier", "median_days"], ["Actera", 14], "supplier", "Actera", "Supplier lead time")).toBe(
      "/supplier/Actera",
    );
    expect(insightRowHref(["topic", "requests"], ["Pricing", 9], "topic", "Pricing", "What customers asked us for")).toContain("/ask?q=");
  });
});
