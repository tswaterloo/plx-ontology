import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { clean, DATA_CHECK, HEAD_TITLE_CLASS, shownOfTotal, FILLING_MAX_RETRIES, fillingRetryDelay, fitLayout, formatHomeMetric, insightRowHref, isNonScalarMeasure, kpiCompareText, kpiCompareTone, kpiDeltas, latePoBadgeState, totalsPerCurrency, monthFigure, NEEDS_ORDER, needsOrder, SECTIONS, orderInsightListRows, replyUnknownNote, pickInsightListColumns, pickKpiFallbackId, presetFor, presetLayout, viewAsHomeMods } from "./home-modules";
import { isPercentageMetric } from "@/components/insights/bento-layout";
import { leftOutLines } from "@/lib/left-out";
import { isDecision, isPricingAlert } from "../_core/data";
import type { HomeNeedItem, InsightInfo } from "@/lib/types";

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
    const execMods = presetLayout("exec").mods;
    const lists = execMods.filter((m) => m.type === "insight").map((m) => m.insight);
    expect(lists).toEqual(["receivables_to_chase", "customers_waiting"]);
    // Pulse precedes the two 6-col list cards so late+assist+pulse (4+4+4) and list+list-waiting (6+6) fill 12 cols with no right chasm
    expect(execMods.findIndex((m) => m.type === "pulse")).toBeLessThan(execMods.findIndex((m) => m.insight === "receivables_to_chase"));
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
  it("takes the server's scalar measures as cards in order, three on top and the rest in the pulse", () => {
    const l = fitLayout({ basis: "work", measures: ["measure_late_purchase_orders", "measure_payables_open", "measure_purchases_ordered", "measure_purchase_orders_placed"] }, "sales");
    expect(l?.mods.filter((m) => m.type === "kpi").map((m) => m.insight)).toEqual(["measure_late_purchase_orders", "measure_payables_open", "measure_purchases_ordered"]);
    expect(l?.mods.find((m) => m.type === "pulse")?.metrics).toEqual(["measure_purchase_orders_placed"]);
    // no list panels or department sections from the org chart's department
    expect(l?.mods.some((m) => m.type === "insight" || m.type === "late")).toBe(false);
    expect(l?.mods.find((m) => m.type === "needs")?.sections).toEqual(["decisions", "waiting"]);
  });
  it("filters non-scalar grouped breakdown measures out of KPI cards and Pulse slots", () => {
    const measures = [
      { id: "late_purchase_orders", sql: "SELECT count(DISTINCT handle) AS value FROM purchase_orders" },
      { id: "po_count_and_value_by_supplier", sql: "SELECT supplier, total_currency AS currency, count(DISTINCT handle) AS po_count, sum(total) AS po_value FROM purchase_orders GROUP BY supplier, total_currency" },
      { id: "purchases_ordered", sql: "SELECT date_trunc('month', issued_at) AS month, sum(total) AS value FROM purchase_orders GROUP BY m" },
      { id: "purchase_orders_placed", sql: "SELECT date_trunc('month', issued_at) AS month, count(DISTINCT handle) AS value FROM purchase_orders GROUP BY m" },
      { id: "open_orders", sql: "SELECT count(DISTINCT handle) AS value FROM sales_orders" },
      { id: "awaiting_reply_by_person", sql: "SELECT person, count(*) AS threads_waiting FROM emails GROUP BY person" },
    ];
    expect(isNonScalarMeasure("measure_po_count_and_value_by_supplier", measures)).toBe(true);
    expect(isNonScalarMeasure("measure_awaiting_reply_by_person", measures)).toBe(true);
    expect(isNonScalarMeasure("measure_purchases_ordered", measures)).toBe(false);
    expect(isNonScalarMeasure("measure_purchases_by_category")).toBe(false);

    const l = fitLayout(
      {
        basis: "work",
        measures: [
          "measure_late_purchase_orders",
          "measure_po_count_and_value_by_supplier",
          "measure_purchases_ordered",
          "measure_purchase_orders_placed",
          "measure_awaiting_reply_by_person",
          "measure_open_orders",
        ],
      },
      "purchasing",
      measures,
    );
    expect(l?.mods.filter((m) => m.type === "kpi").map((m) => m.insight)).toEqual([
      "measure_late_purchase_orders",
      "measure_purchases_ordered",
      "measure_purchase_orders_placed",
    ]);
    expect(l?.mods.find((m) => m.type === "pulse")?.metrics).toEqual(["measure_open_orders"]);
  });
  it("keeps the 12-08 company desk for the company basis: every panel in its place, the cards the person's own tiles", () => {
    const exec = presetLayout("exec").mods;
    const none = fitLayout({ basis: "company" }, "production")!.mods;
    // no own tile: no card, and every other module of the desk stays where it was
    expect(none.map((m) => m.key)).toEqual(exec.filter((m) => m.type !== "kpi" && m.type !== "pulse").map((m) => m.key));
    expect(none.some((m) => m.type === "late")).toBe(true);
    expect(none.filter((m) => m.type === "insight").map((m) => m.insight)).toEqual(exec.filter((m) => m.type === "insight").map((m) => m.insight));
    const two = fitLayout({ basis: "company", measures: ["t0000000000000001", "t0000000000000002"] }, "production")!.mods;
    expect(two.filter((m) => m.type === "kpi").map((m) => m.insight)).toEqual(["t0000000000000001", "t0000000000000002"]);
    const five = fitLayout({ basis: "company", measures: ["t1", "t2", "t3", "t4", "t5"] }, "production")!.mods;
    expect(five.find((m) => m.type === "pulse")?.metrics).toEqual(["t4", "t5"]);
    expect(five.findIndex((m) => m.type === "late")).toBe(exec.findIndex((m) => m.type === "late"));
  });
  it("gives no start without measured work (the org-chart start stands)", () => {
    expect(fitLayout({ basis: "none", measures: [] }, "sales")).toBeNull();
    expect(fitLayout({ basis: "unread" }, "sales")).toBeNull();
    expect(fitLayout(null, "sales")).toBeNull();
  });
  it("a person with no tiles of their own gets no metric cards (owner 12-09: nothing preloaded)", () => {
    const l = fitLayout({ basis: "work", measures: [] }, "sales");
    expect(l).not.toBeNull();
    expect(l!.mods.filter((m) => m.type === "kpi" || m.type === "pulse")).toEqual([]);
    expect(l!.mods.map((m) => m.type)).toEqual(["ask", "needs", "today", "assist"]);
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

describe("TA10: Customers gone quiet revenue ordering, column pick, and purchasing preset", () => {
  const cols = [
    "customer",
    "customer_chain",
    "currency",
    "last_invoiced",
    "days_since_last_invoice",
    "revenue_in_the_year_before",
    "invoice_days",
    "chain_still_invoiced",
  ];

  it("ranks Customers gone quiet by revenue descending instead of alphabetically, and falls back to invoice frequency when revenue is masked", () => {
    const rows = [
      ["26DA9 Delta Hotels Toronto", null, "CAD", "2026-01-20", 317, 793.16, 3, false],
      ["Sweat Houz", null, "USD", "2026-08-18", 107, 58190.98, 8, null],
      ["Amazon Warehouse", "AMAZON.COM MARKETPLACE", "USD", "2026-04-09", 238, 227061.16, 4, false],
    ];
    const sorted = orderInsightListRows("customers_lost", cols, rows);
    expect(sorted.map((r) => r[0])).toEqual(["Amazon Warehouse", "Sweat Houz", "26DA9 Delta Hotels Toronto"]);

    const maskedRows = [
      ["26DA9 Delta Hotels Toronto", null, null, "2026-01-20", 317, null, 2, false],
      ["Glencoe Golf", null, null, "2026-08-14", 111, null, 13, false],
      ["Sweat Houz", null, null, "2026-08-18", 107, null, 8, null],
    ];
    const sortedMasked = orderInsightListRows("customers_lost", cols, maskedRows);
    expect(sortedMasked.map((r) => r[0])).toEqual(["Glencoe Golf", "Sweat Houz", "26DA9 Delta Hotels Toronto"]);
  });

  it("surfaces primary chart.y revenue column on Home and skips all-null finance-masked columns", () => {
    const withRev = [["Amazon Warehouse", "AMAZON", "USD", "2026-04-09", 238, 227061.16, 4, false]];
    expect(pickInsightListColumns(cols, withRev, ["revenue_in_the_year_before"], 2).map((x) => x.c)).toEqual([
      "customer",
      "revenue_in_the_year_before",
      "last_invoiced",
    ]);

    const masked = [["Glencoe Golf", null, null, "2026-08-14", 111, null, 13, false]];
    expect(pickInsightListColumns(cols, masked, ["revenue_in_the_year_before"], 2).map((x) => x.c)).toEqual([
      "customer",
      "last_invoiced",
      "days_since_last_invoice",
    ]);
  });

  it("keeps Customers gone quiet off the purchasing preset and migrates saved purchasing layouts once while preserving sales/exec/finance", () => {
    expect(presetLayout("purchasing").mods.some((m) => m.insight === "customers_lost")).toBe(false);
    expect(presetLayout("purchasing").mods.some((m) => m.insight === "supplier_lead_time")).toBe(true);
    expect(presetLayout("sales").mods.some((m) => m.insight === "customers_lost")).toBe(true);

    const savedBuyer = {
      v: 2,
      preset: "purchasing",
      density: "comfortable",
      mods: [{ key: "list", type: "insight", size: "l", insight: "customers_lost" }],
    };
    const cleaned = clean(savedBuyer, presetLayout("purchasing"));
    expect(cleaned.mods.map((m) => m.insight)).toEqual(["supplier_lead_time"]);
    // Manual re-add after migration sticks
    const manual = { ...cleaned, mods: [...cleaned.mods, { key: "custom", type: "insight" as const, size: "m" as const, insight: "customers_lost" }] };
    expect(clean(manual, presetLayout("purchasing")).mods.map((m) => m.insight)).toEqual(["supplier_lead_time", "customers_lost"]);
  });
});

describe("Home KPI layout safety and percent formatting (P1-1, P2-3)", () => {
  it("formats share/rate/percent measures with a % suffix while keeping counts and currencies intact", () => {
    const moneyStub = (n: number, c: string) => (c === "CAD" ? `$${n}` : `US$${n}`);
    expect(formatHomeMetric(9, null, false, true, moneyStub)).toBe("9%");
    expect(formatHomeMetric(9.2, null, false, true, moneyStub)).toBe("9.2%");
    expect(formatHomeMetric(422, null, false, false, moneyStub)).toBe("422");
    expect(formatHomeMetric(1200, "CAD", true, false, moneyStub)).toBe("CA$1200");

    const lateShare = { id: "measure_late_order_share", title: "Share of open orders that are late" } as InsightInfo;
    expect(isPercentageMetric(lateShare)).toBe(true);
    const yieldItem = { id: "measure_batch_yield", title: "Batch yield" } as InsightInfo;
    expect(isPercentageMetric(yieldItem)).toBe(true);
    const openOrders = { id: "measure_open_orders", title: "Open sales orders" } as InsightInfo;
    expect(isPercentageMetric(openOrders)).toBe(false);
  });

  it("allows .kpi-trend to grow vertically for multi-line exclusion notes without overlapping title or figure", () => {
    const wCss = readFileSync(join(process.cwd(), "src/app/(w)/w.css"), "utf8");
    expect(wCss).not.toMatch(/\.kpi-trend\s*\{[^}]*(?:^|[;\s{])height:\s*44px/m);
    expect(wCss).not.toMatch(/\.kpi-trend\s*\{[^}]*flex:\s*0\s+0\s+44px/);
    expect(wCss).toMatch(/\.kpi-trend\s*\{[^}]*min-height:\s*44px[^}]*height:\s*auto/s);
    expect(wCss).toContain(".kpi-trend-note");
  });

  it("deduplicates redacted KPI fallback selection against sibling KPIs and never duplicates Purchase orders placed (P1-1)", () => {
    const catalog = [
      { id: "measure_late_purchase_orders" },
      { id: "measure_purchases_ordered" },
      { id: "measure_purchase_orders_placed" },
      { id: "measure_open_orders" },
      { id: "measure_batches_produced" },
      { id: "measure_po_by_supplier" },
    ];
    // Buyer has @late in kpi-1, redacted measure_purchases_ordered in kpi-2, measure_purchase_orders_placed in kpi-3
    const fb = pickKpiFallbackId(
      "kpi-2",
      "measure_purchases_ordered",
      ["@late", "measure_purchase_orders_placed"],
      catalog,
    );
    expect(fb).toBe("measure_open_orders");
    expect(fb).not.toBe("measure_purchase_orders_placed");
    expect(fb).not.toBe("measure_late_purchase_orders");
    expect(fb).not.toBe("measure_po_by_supplier");

    // When no distinct scalar measure remains, returns undefined rather than duplicating a sibling
    const tinyCatalog = [
      { id: "measure_purchases_ordered" },
      { id: "measure_purchase_orders_placed" },
      { id: "measure_late_purchase_orders" },
    ];
    expect(
      pickKpiFallbackId("kpi-2", "measure_purchases_ordered", ["@late", "measure_purchase_orders_placed"], tinyCatalog),
    ).toBeUndefined();
  });

  it("uses extended bounded retry backoff (~40s) for cold HTTP 425 insight_filling (P1-2)", () => {
    expect(FILLING_MAX_RETRIES).toBe(7);
    expect(fillingRetryDelay(0)).toBe(1500);
    expect(fillingRetryDelay(1)).toBe(3000);
    expect(fillingRetryDelay(2)).toBe(5000);
    expect(fillingRetryDelay(3)).toBe(8000);
    expect(fillingRetryDelay(4)).toBe(10000);
    expect(fillingRetryDelay(5)).toBe(12000);
    expect(fillingRetryDelay(6)).toBe(12000);
  });

  it("keeps mobile Ask header and Assist tabs clear of the floating sidebar toggle at 390px (P2-1, P2-2)", () => {
    const wCss = readFileSync(join(process.cwd(), "src/app/(w)/w.css"), "utf8");
    expect(wCss).toMatch(/header\.ask-bar\[data-toolbar\][\s\S]*margin:\s*12px 14px 0 60px !important/);
    expect(wCss).toMatch(/\.assist-head \.queues\s*\{[^}]*flex-wrap:\s*wrap/);
  });

  it("says N of M whenever a list shows fewer rows than it has", () => {
    expect(shownOfTotal(8, 9)).toBe("8 of 9");
    expect(shownOfTotal(5, 9)).toBe("5 of 9");
    expect(shownOfTotal(9, 9)).toBeNull();
    expect(shownOfTotal(0, 9)).toBeNull();
  });

  it("flags a late PO only for what its data says, never for its age", () => {
    // 257 days late from a real header date is late, red, with its date basis in the title
    const old = latePoBadgeState({ days_late: 257, stale: false, reason: "Needed by 2026-03-22, still open" });
    expect(old).toEqual({ tone: "bad", label: "257 days", title: "Needed by 2026-03-22, still open" });

    // Backend-stale PO -> calm neutral badge
    const stalePo = latePoBadgeState({ days_late: 310, stale: true, reason: "No activity" });
    expect(stalePo).toMatchObject({ tone: "stale", label: "310 days · may be closed" });

    // A data issue the server names is said beside the days, with its words
    const issue = latePoBadgeState({ days_late: 9, stale: false, reason: `Needed by 2026-03-22, still open; ${DATA_CHECK} the header total 19662 USD differs from its lines' 17400 USD` });
    expect(issue).toMatchObject({ tone: "warn", label: "9 days · check data" });
    expect(issue?.title).toMatch(/^data check: the header total/);

    expect(latePoBadgeState({ days_late: 21, stale: false, reason: "Late" })).toMatchObject({ tone: "bad", label: "21 days" });
    expect(latePoBadgeState({ days_late: 7, stale: false })).toEqual({ tone: "warn", label: "7 days" });
    expect(latePoBadgeState({ days_late: null, stale: false })).toBeNull();
    expect(latePoBadgeState({ days_late: 0, stale: false })).toBeNull();
    expect(latePoBadgeState({ days_late: -3, stale: false })).toBeNull();
    expect(latePoBadgeState({ days_late: Number.NaN, stale: false })).toBeNull();

    // Legacy saved exec layout with size:"l" on receivables_to_chase normalizes to paired 6+6 ("m")
    const legacyExec = {
      v: 2,
      preset: "exec",
      density: "comfortable",
      asksOnly: true,
      waitingBack: true,
      execGridBalanced: true,
      mods: [
        { key: "list", type: "insight", size: "l", insight: "receivables_to_chase" },
        { key: "list-waiting", type: "insight", size: "m", insight: "customers_waiting" },
      ],
    };
    const migrated = clean(legacyExec, presetLayout("exec"));
    expect(migrated.mods.map((m) => [m.insight, m.size])).toEqual([
      ["receivables_to_chase", "m"],
      ["customers_waiting", "m"],
    ]);
  });
});

describe("a KPI card's comparison, in plain words (12-05 owner walk: \"-4%\" with no \"vs what\")", () => {
  it("says the direction, the size and what it is compared with", () => {
    expect(kpiCompareText([{ pct: -4.2, cur: null, vs: "vs October" }])).toBe("Down 4% on October");
    expect(kpiCompareText([{ pct: 12.6, cur: null, vs: "vs October" }])).toBe("Up 13% on October");
    expect(kpiCompareText([{ pct: 0.3, cur: null, vs: "vs October" }])).toBe("No change on October");
    expect(kpiCompareText([])).toBeNull();
    expect(kpiCompareText([{ pct: Number.NaN, cur: null, vs: "vs October" }])).toBeNull();
  });
  it("gives each currency its own change, never one currency's standing for the card, and is drawn neutral when they disagree", () => {
    const two = [{ pct: 29, cur: "CAD", vs: "vs October" }, { pct: -29, cur: "USD", vs: "vs October" }];
    expect(kpiCompareText(two)).toBe("CAD up 29%, USD down 29% on October");
    expect(kpiCompareTone(two)).toBe("flat");
    expect(kpiCompareTone([{ pct: -4, cur: null, vs: "vs October" }])).toBe("down");
    expect(kpiCompareTone([{ pct: 3, cur: "CAD", vs: "vs October" }, { pct: 8, cur: "USD", vs: "vs October" }])).toBe("up");
    expect(kpiCompareText([{ pct: 5, cur: "CAD", vs: "vs October" }, { pct: -2, cur: "USD", vs: "vs September" }])).toBe("CAD up 5% on October, USD down 2% on September");
  });
});

describe("a Home list in more than one currency shows a total per currency (12-05 walk: CA$ and US$ rows, no total)", () => {
  const money = [{ c: "overdue", j: 1 }, { c: "overdue_over_60", j: 2 }];
  it("sums each money column per currency over every row, in whole cents, CAD first", () => {
    const rows = [["Three Ships", "281812.10", "0", "CAD"], ["A1 American", "396553.05", "159242.00", "USD"], ["Sahajan", "51870.20", "0", "CAD"], ["Diversified", "150119.90", null, "USD"]];
    expect(totalsPerCurrency(rows, money, 3)).toEqual([
      { currency: "CAD", rows: 2, sums: { overdue: 333682.3, overdue_over_60: 0 } },
      { currency: "USD", rows: 2, sums: { overdue: 546672.95, overdue_over_60: 159242 } },
    ]);
  });
  it("has none for a list in one currency, with no currency column, or with no money column", () => {
    expect(totalsPerCurrency([["a", "1", "2", "CAD"], ["b", "3", "4", "CAD"]], money, 3)).toEqual([]);
    expect(totalsPerCurrency([["a", "1", "2"]], money, -1)).toEqual([]);
    expect(totalsPerCurrency([["a", "1", "CAD"], ["b", "2", "USD"]], [{ c: "threads_waiting", j: 1 }], 2)).toEqual([]);
  });
  it("loses no row at 1, 10 and 60 rows, and 0.10 + 0.20 is 0.30 exactly", () => {
    for (const n of [1, 10, 60]) {
      const rows = Array.from({ length: n }, (_, i) => [`c${i}`, "0.10", "0.20", i % 2 ? "USD" : "CAD"]);
      const got = totalsPerCurrency(rows, money, 3);
      if (n === 1) { expect(got).toEqual([]); continue; }
      const cad = Math.ceil(n / 2), usd = Math.floor(n / 2);
      expect(got).toEqual([
        { currency: "CAD", rows: cad, sums: { overdue: Number((cad * 0.1).toFixed(2)), overdue_over_60: Number((cad * 0.2).toFixed(2)) } },
        { currency: "USD", rows: usd, sums: { overdue: Number((usd * 0.1).toFixed(2)), overdue_over_60: Number((usd * 0.2).toFixed(2)) } },
      ]);
    }
  });
});

describe("needs-you sections never hide a current item", () => {
  it("lists the chosen sections first, then every other section", () => {
    expect(needsOrder(NEEDS_ORDER.exec)).toEqual(["decisions", "waiting", "holds", "customers", "other"]);
    expect(needsOrder(undefined)).toEqual(SECTIONS);
  });
  it("lists only its own section for a card made for one section", () => {
    expect(needsOrder(["holds"])).toEqual(["holds"]);
  });
});

describe("replyUnknownNote (Customers waiting on us: conversations whose answer cannot be seen)", () => {
  const cols = ["customer", "threads_reply_unknown", "oldest_days", "latest_ask", "reason"];
  const why = "no mail we sent is captured in the mailbox it came to";
  it("totals the conversations over every customer and states the reason", () => {
    const note = replyUnknownNote(cols, [["A", 14, 3, "x", why], ["B", "2", 1, "y", why]]);
    expect(note?.count).toBe(16);
    expect(note?.text).toBe(`16 more conversations not counted: reply unknown (${why})`);
  });
  it("uses the singular and says nothing when there are none or the column is absent", () => {
    expect(replyUnknownNote(cols, [["A", 1, 3, "x", why]])?.text).toContain("1 more conversation not");
    expect(replyUnknownNote(cols, [])).toBeNull();
    expect(replyUnknownNote(["customer"], [["A"]])).toBeNull();
  });
});

describe("Home card headings", () => {
  it("wrap beside the card's link instead of being cut to a stub (12-06: 'Late purchase …')", () => {
    expect(HEAD_TITLE_CLASS).not.toMatch(/\btruncate\b/);
    expect(HEAD_TITLE_CLASS).toMatch(/\bline-clamp-2\b/);
    expect(HEAD_TITLE_CLASS).toMatch(/\bbreak-words\b/);
  });
});

import { servedIds, servedMods } from "./home-modules";

describe("a saved Home layout naming an id the server no longer serves (12-09: GET measure_stock_on_hand -> 404 every visit)", () => {
  const mods = [
    { key: "ask", type: "ask", size: "xl" },
    { key: "kpi-1", type: "kpi", size: "s", insight: "measure_stock_on_hand" },
    { key: "kpi-2", type: "kpi", size: "s", insight: "t0123456789abcdef" },
    { key: "kpi-3", type: "kpi", size: "s", insight: "@late" },
    { key: "list", type: "insight", size: "m", insight: "receivables_to_chase" },
    { key: "list-gone", type: "insight", size: "m", insight: "planner_open" },
    { key: "pulse", type: "pulse", size: "s", metrics: ["measure_revenue", "t0123456789abcdef"] },
    { key: "pulse-gone", type: "pulse", size: "s", metrics: ["measure_revenue"] },
    { key: "late", type: "late", size: "s" },
  ] as Parameters<typeof servedMods>[0];
  const served = servedIds([{ id: "t0123456789abcdef" }], [{ panel: "receivables_to_chase" }]);

  it("leaves off every card reading a gone id and keeps the rest, pulse narrowed to what is served", () => {
    const got = servedMods(mods, served, false);
    expect(got.map((m) => m.key)).toEqual(["ask", "kpi-2", "kpi-3", "list", "pulse", "late"]);
    expect(got.find((m) => m.key === "pulse")?.metrics).toEqual(["t0123456789abcdef"]);
  });

  it("reads no id before the served list is in (no request for a gone card), and keeps all when that list failed", () => {
    expect(servedMods(mods, null, false).map((m) => m.key)).toEqual(["ask", "late"]);
    expect(servedMods(mods, null, true)).toHaveLength(mods.length);
  });
});
