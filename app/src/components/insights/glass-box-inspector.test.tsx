import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { InsightInfo, InsightList, InsightResult } from "@/lib/types";

// The reader: an owner/Team reader (ops) sees the builder's tools (SQL, Decision Bot); anyone else not.
const reader = vi.hoisted(() => ({ ops: true }));
vi.mock("@/components/auth", () => ({
  useAuth: () => ({ state: { status: "signed-in", me: { principal: "p", ops_reader: reader.ops } }, refresh: () => undefined }),
}));
const sendNoteFeedbackMock = vi.fn().mockResolvedValue({ ok: true });

vi.mock("@/lib/api", () => ({
  getInsight: vi.fn(),
  saveInsight: vi.fn(),
  deleteInsight: vi.fn(),
  setInsightSchedule: vi.fn(),
  readInsightFiltered: vi.fn(),
  proposeMeasureCandidate: vi.fn(),
  getMemory: vi.fn().mockResolvedValue({ available: true, items: [] }),
  saveMemory: vi.fn(),
  forgetMemory: vi.fn(),
  sendNoteFeedback: (...a: unknown[]) => sendNoteFeedbackMock(...a),
  streamWhy: vi.fn(),
  getMeasureCandidates: vi.fn().mockResolvedValue({ candidates: [], counts: { pending: 0, approved: 0, dismissed: 0 }, total: 0, can_review: true }),
  getObserved: vi.fn().mockResolvedValue({ available: true, days: [], failures: [] }),
  getGaps: vi.fn().mockResolvedValue({ on: true, gaps: [] }),
  getAssistWorkflows: vi.fn().mockResolvedValue({ status: "ok", workflows: [], templates: [], routines: [] }),
  getFeedback: vi.fn().mockResolvedValue({ entries: [], all_readers: false }),
  getAllFeedback: vi.fn().mockResolvedValue({ entries: [], all_readers: false }),
  getInsightNews: vi.fn().mockResolvedValue({ items: [] }),
  putAwayInsightNews: vi.fn().mockResolvedValue(undefined),
  setFeedbackStatus: vi.fn(),
}));

import {
  DualCurrencyBadge,
  EmptyChartNotice,
  GlassBoxInspector,
  buildDrillDownAskHref,
  buildRecordsCsv,
  buildRecordsMarkdownTable,
  computeBenchmarkSnapshot,
  computeDualCurrencyDisplay,
  csvDownloadFileName,
  deriveGlassBoxScope,
  deriveTrustTier,
  MeasureChecksContext,
  detectTileCurrency,
  escapeCsvCell,
  extractActivePredicates,
  extractUnderlyingPreviewRows,
} from "./glass-box-inspector";
import { InsightsDashboard } from "./dashboard";

const revenueTile: InsightInfo = {
  id: "measure_rev_gb",
  title: "Monthly revenue invoiced",
  about: "Posted sales invoice net revenue grouped by month.",
  group: "Measures: Finance",
  saved: false,
  question: "Show monthly revenue invoiced",
  schedule: "",
  notify: "never",
  chart: { kind: "line", x: "month", y: ["revenue"] },
  measure: {
    id: "rev_gb",
    name: "Monthly revenue invoiced",
    definition: "Sum of posted BC sales invoice net lines excluding voided documents.",
    owner: "Finance",
    version: "v3",
    defined_on: "2026-11-20",
  },
};

// the same read with the rate its own invoices state per row (Sage's 1.25: never a constant)
const withInvoiceRate = (r: InsightResult): InsightResult => ({
  ...r,
  columns: [...(r.columns ?? []), "fx_rate"],
  rows: (r.rows ?? []).map((row) => [...row, "1.2500"]),
});

const revenueResult: InsightResult = {
  ...revenueTile,
  sql: "SELECT month, customer, revenue, row_count FROM biz.bc_sales_invoices WHERE status = 'Posted' ORDER BY month",
  columns: ["month", "customer", "revenue", "row_count"],
  rows: [
    ["2026-09-01", "Northstar Retail", "120000.00", "42"],
    ["2026-10-01", "Harbor Wholesale", "145000.50", "51"],
    ["2026-11-01", "Summit Goods", "180000.00", "63"],
  ],
  people: [null, null, null],
  row_count: 3,
  truncated: false,
  as_of: "2026-11-28",
  read_at: "2026-11-28T17:55:00Z",
  excluded: [
    { parameter: "drafts", says: "draft invoices", n: 4, why: "unposted" },
  ],
  work: {
    views: ["biz.bc_sales_invoices"],
    filters: [{ index: 0, text: "status = Posted" }],
    sql: "SELECT month, customer, revenue FROM biz.bc_sales_invoices WHERE status = 'Posted'",
  } as unknown as InsightResult["work"],
  drawn: {
    kind: "line",
    title: "Monthly revenue invoiced",
    x: "month",
    labels: ["2026-09", "2026-10", "2026-11"],
    series: [{ name: "revenue", values: [120000, 145000.5, 180000] }],
    currency: "USD",
    as_of: "2026-11-28",
  },
};
const revenueResultFx = withInvoiceRate(revenueResult);


beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  sendNoteFeedbackMock.mockReset().mockResolvedValue({ ok: true });
});

afterEach(() => {
  cleanup();
});

describe("Insights Glass-Box Inspector pure helpers", () => {
  it("detects currency basis, ERP source, and computes Dual CAD/USD display with explicit FX attribution", () => {
    const basis = detectTileCurrency(revenueTile, revenueResultFx);
    expect(basis.primary).toBe("USD");
    expect(basis.isMonetary).toBe(true);
    expect(basis.erpBasis).toBe("BC functional");
    expect(basis.fxRateUsdToCad).toBe(1.25);   // the rate the rows state, never a constant
    expect(detectTileCurrency(revenueTile, revenueResult).fxRateUsdToCad).toBeNull();   // none stated: none invented

    expect(computeDualCurrencyDisplay(100000, "USD", { compact: false })).toBeNull();
    const dualUsd = computeDualCurrencyDisplay(100000, "USD", { compact: false, fxRateUsdToCad: 1.38 });
    expect(dualUsd).not.toBeNull();
    expect(dualUsd?.primaryCurrency).toBe("USD");
    expect(dualUsd?.counterpartCurrency).toBe("CAD");
    expect(dualUsd?.counterpartAmount).toBeCloseTo(138000, 2);
    expect(dualUsd?.rateLabel).toContain("1 USD = 1.3800 CAD");

    const dualCad = computeDualCurrencyDisplay(138000, "CAD", { compact: true, fxRateUsdToCad: 1.38 });
    expect(dualCad?.counterpartCurrency).toBe("USD");
    expect(dualCad?.counterpartAmount).toBeCloseTo(100000, 1);

    expect(computeDualCurrencyDisplay(42, null)).toBeNull();
  });

  it("derives full glass-box scope (formula, date window, sources, freshness, exclusions)", () => {
    const scope = deriveGlassBoxScope(revenueTile, revenueResult);
    expect(scope.formula).toContain("Sum of posted BC sales invoice net lines");
    expect(scope.dateWindow).toBe("2026-09 to 2026-11");
    expect(scope.entityScope).toBe("Finance");
    expect(scope.sources).toEqual(["biz.bc_sales_invoices"]);
    expect(scope.excludedRules[0]).toContain("draft invoices");
    expect(scope.freshnessParts.join(" ")).toContain("3 rows");
  });

  it("extracts clickable underlying records preview without internal columns", () => {
    const preview = extractUnderlyingPreviewRows(revenueTile, revenueResult, 6);
    expect(preview.columns).toEqual(["month", "customer", "revenue"]);
    expect(preview.columns).not.toContain("row_count");
    expect(preview.rows).toHaveLength(3);
    const customerCell = preview.rows[0].cells[1];
    expect(customerCell.display).toBe("Northstar Retail");
    expect(customerCell.href).toBe("/ask?find=Northstar%20Retail");
    expect(preview.rows[0].drillHref).toContain("/ask?q=");
  });

  it("builds 1-click drill-down Ask URL carrying metric name, date window, currency, views, and filters", () => {
    const href = buildDrillDownAskHref(revenueTile, revenueResult, {
      selectedPoint: "2026-11",
      advanced: true,
    });
    const plain = decodeURIComponent(buildDrillDownAskHref(revenueTile, revenueResult, { selectedPoint: "2026-11" }));
    expect(plain).not.toContain("biz.");   // the view names are the builder's
    expect(plain).toContain("window: 2026-09 to 2026-11");
    const decoded = decodeURIComponent(href);
    expect(decoded).toContain("/ask?q=");
    expect(decoded).toContain("Monthly revenue invoiced");
    expect(decoded).toContain("2026-11");
    expect(decoded).toContain("window: 2026-09 to 2026-11");
    expect(decoded).toContain("currency: USD");
    expect(decoded).toContain("views: biz.bc_sales_invoices");
    expect(decoded).toContain("status = Posted");
  });

  it("computes real benchmark snapshot (latest vs prior and period average)", () => {
    const snap = computeBenchmarkSnapshot(revenueResult);
    expect(snap).not.toBeNull();
    expect(snap?.latestLabel).toBe("2026-11");
    expect(snap?.latestValue).toBe(180000);
    expect(snap?.periodCount).toBe(3);
    expect(snap?.averageValue).toBeCloseTo((120000 + 145000.5 + 180000) / 3, 2);
    expect(snap?.deltaVsAvgPct).toBeGreaterThan(0);
  });
});

describe("GlassBoxInspector, DualCurrencyBadge & EmptyChartNotice components", () => {
  it("renders formula, dual currency badge, source tables, copyable SQL and underlying rows; no Refresh or second ask inside it", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    render(<GlassBoxInspector advanced item={revenueTile} data={revenueResultFx} headlineValue={180000} />);

    expect(screen.getByTestId("glass-box-formula-measure_rev_gb")).toHaveTextContent(
      "Sum of posted BC sales invoice net lines",
    );
    expect(screen.getByTestId("glass-box-window-measure_rev_gb")).toHaveTextContent("2026-09 to 2026-11");
    expect(screen.getByTestId("glass-box-currency-measure_rev_gb")).toHaveTextContent("USD");
    expect(screen.getByTestId("glass-box-currency-measure_rev_gb")).toHaveTextContent("CAD");
    expect(screen.getByTestId("glass-box-lineage-measure_rev_gb")).toHaveTextContent("biz.bc_sales_invoices");
    expect(screen.getByTestId("glass-box-sql-measure_rev_gb")).toHaveTextContent("SELECT month, customer, revenue");
    expect(screen.getByTestId("glass-box-records-measure_rev_gb")).toHaveTextContent("Northstar Retail");

    // the card's Ask about this and the menu's Refresh are the only ones (owner 12-02: no duplicates)
    expect(screen.queryByTestId("glass-box-drill-ask-measure_rev_gb")).toBeNull();
    expect(screen.queryByRole("button", { name: "Refresh" })).toBeNull();

    fireEvent.click(screen.getByTestId("glass-box-copy-sql-measure_rev_gb"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(revenueResultFx.sql));
    expect(screen.getByTestId("glass-box-copy-sql-measure_rev_gb")).toHaveTextContent("Copied");
  });

  it("a reader who is not the owner or a Team reader gets the formula, window, currency and records, never SQL or table names", () => {
    render(<GlassBoxInspector item={revenueTile} data={revenueResult} headlineValue={180000} />);
    expect(screen.getByTestId("glass-box-formula-measure_rev_gb")).toHaveTextContent("Sum of posted BC sales invoice net lines");
    expect(screen.getByTestId("glass-box-records-measure_rev_gb")).toHaveTextContent("Northstar Retail");
    expect(screen.queryByTestId("glass-box-lineage-measure_rev_gb")).toBeNull();
    expect(screen.queryByTestId("glass-box-sql-measure_rev_gb")).toBeNull();
    expect(screen.queryByTestId("glass-box-copy-sql-measure_rev_gb")).toBeNull();
    expect(document.body.textContent).not.toMatch(/SELECT|biz\.bc_sales_invoices|Live SQL view/);
  });

  it("renders DualCurrencyBadge with functional currency and reference FX conversion", () => {
    const none = render(<DualCurrencyBadge amount={50000} currency="USD" />);
    expect(screen.queryByTestId("dual-currency-badge")).toBeNull();   // no stated rate: no converted figure
    none.unmount();
    render(<DualCurrencyBadge amount={50000} currency="USD" fxRateUsdToCad={1.25} fxSourceLabel="Invoice FX 1 USD = 1.2500 CAD" />);
    const badge = screen.getByTestId("dual-currency-badge");
    expect(badge).toHaveTextContent("USD");
    expect(badge).toHaveTextContent("CAD");
    expect(badge).toHaveTextContent("1 USD = 1.2500 CAD");
  });

  it("explains empty filtered charts clearly and invokes Reset filters / Inspect query", () => {
    const onReset = vi.fn();
    const onInspect = vi.fn();
    const emptyRes: InsightResult = {
      ...revenueResult,
      rows: [],
      row_count: 0,
      drawn: { ...revenueResult.drawn!, labels: [], series: [{ name: "revenue", values: [] }] },
    };

    render(
      <EmptyChartNotice
        item={revenueTile}
        data={emptyRes}
        filtered
        onResetFilters={onReset}
        onInspectQuery={onInspect}
      />,
    );

    expect(screen.getByTestId("empty-chart-notice-measure_rev_gb")).toHaveTextContent("0 rows matched this filter.");
    fireEvent.click(screen.getByTestId("empty-reset-filters-measure_rev_gb"));
    expect(onReset).toHaveBeenCalledTimes(1);
    fireEvent.click(screen.getByTestId("empty-inspect-query-measure_rev_gb"));
    expect(onInspect).toHaveBeenCalledTimes(1);
  });

  it("a card has four plainly named actions, each explained; the comparisons are under its menu; no Decision Bot or mode switch on the page", async () => {
    const list: InsightList = {
      scope: "everyone",
      saving: true,
      items: [revenueTile],
    };

    render(
      <InsightsDashboard
        list={list}
        onChanged={vi.fn()}
        feed={{ measure_rev_gb: { result: revenueResultFx } }}
        streaming={false}
      />,
    );

    // Monetary KPI shows Dual CAD/USD badge immediately
    expect(screen.getByTestId("kpi-dual-currency")).toHaveTextContent("USD");
    expect(screen.getByTestId("kpi-dual-currency")).toHaveTextContent("CAD");

    const actions = within(screen.getByTestId("tile-genie-chips-measure_rev_gb")).getAllByRole("button");
    expect(actions.map((b) => b.textContent)).toEqual(["Show the rows", "How it's calculated", "Why did it change?", "Ask about this"]);
    for (const b of actions) expect(b.getAttribute("title")?.length ?? 0).toBeGreaterThan(20);
    // none of the old duplicates is anywhere on the card
    const card = screen.getByTestId("insight-measure_rev_gb");
    for (const gone of ["Explain top driver", "Show underlying rows", "Drill down in Ask", "Details", "Explain"]) {
      expect(within(card).queryByRole("button", { name: gone })).toBeNull();
    }
    expect(within(card).queryByRole("link", { name: /Ask/ })).toBeNull();

    fireEvent.click(screen.getByTestId("tile-how-calc-measure_rev_gb"));
    expect(await screen.findByTestId("glass-box-inspector-measure_rev_gb")).toBeTruthy();

    // the comparisons are in the card's menu, named for what they do
    fireEvent.click(screen.getByTestId("tile-menu-measure_rev_gb"));
    expect(screen.getByTestId("tile-chip-fx-measure_rev_gb")).toHaveTextContent("Compare CAD and USD");
    fireEvent.click(screen.getByTestId("tile-chip-fx-measure_rev_gb"));
    expect(await screen.findByTestId("tile-compare-strip-measure_rev_gb")).toHaveTextContent("CAD / USD comparison");
    fireEvent.click(screen.getByTestId("tile-menu-measure_rev_gb"));
    expect(screen.getByTestId("tile-chip-benchmark-measure_rev_gb")).toHaveTextContent("Compare with its usual level");
    fireEvent.click(screen.getByTestId("tile-chip-benchmark-measure_rev_gb"));
    expect(await screen.findByTestId("tile-compare-strip-measure_rev_gb")).toHaveTextContent("Benchmark vs period average");
    // the menu does not repeat the four actions
    fireEvent.click(screen.getByTestId("tile-menu-measure_rev_gb"));
    const menu = screen.getByTestId("tile-menu-popover-measure_rev_gb");
    for (const gone of ["Open in Ask", "Why did it change?", "How it is calculated", "SQL & Data", "Refine or drill down"]) {
      expect(within(menu).queryByText(gone)).toBeNull();
    }

    // one way to ask: no Decision Bot, no Flash/Chat/Agent switch, one Deep switch
    expect(screen.queryByTestId("genie-one-decision-bot-btn")).toBeNull();
    expect(screen.queryByTestId("genie-mode-selector")).toBeNull();
    expect(screen.getByTestId("genie-deep-switch")).toHaveAttribute("role", "switch");
  });

  it("for staff How it is calculated shows no SQL or table names", async () => {
    reader.ops = false;
    try {
    const list: InsightList = {
      scope: "everyone",
      saving: true,
      items: [revenueTile],
    };

      render(
        <InsightsDashboard
          list={list}
          onChanged={vi.fn()}
          feed={{ measure_rev_gb: { result: revenueResult } }}
          streaming={false}
        />,
      );
      expect(screen.queryByTestId("genie-one-decision-bot-btn")).toBeNull();
      expect(screen.getByTestId("tile-how-calc-measure_rev_gb").getAttribute("title")).not.toContain("SQL");
      fireEvent.click(screen.getByTestId("tile-how-calc-measure_rev_gb"));
      expect(await screen.findByTestId("glass-box-inspector-measure_rev_gb")).toBeTruthy();
      expect(screen.queryByTestId("glass-box-sql-measure_rev_gb")).toBeNull();
      expect(screen.queryByTestId("glass-box-lineage-measure_rev_gb")).toBeNull();
      expect(screen.getByTestId("glass-box-inspector-measure_rev_gb")).not.toHaveTextContent("biz.");
    } finally {
      reader.ops = true;
    }
  });
});

describe("Wave 4D Databricks Genie Parity: Trust Tier Badge, Safe CSV/Markdown Export & Predicate Transparency", () => {
  it("says Trusted only when the nightly check vouches for the measure; an agreed measure without it and a custom query are not verified", () => {
    const pass = { status: "trusted" as const, why: "Matched the database in the last nightly check.", checked_at: "2026-12-02T06:20:00Z" };
    const differ = { status: "not_verified" as const, why: "Its definition changed after the last nightly check.", checked_at: "2026-12-02T06:20:00Z" };
    const verified = deriveTrustTier(revenueTile, pass);
    expect(verified.kind).toBe("verified_measure");
    expect(verified.badgeText).toContain("Trusted");
    expect(verified.badgeText).toContain("v3");
    expect(verified.detail).toContain("Finance");
    expect(deriveTrustTier(revenueTile, differ)).toMatchObject({ kind: "measure", detail: expect.stringContaining("definition changed") });
    expect(deriveTrustTier(revenueTile).kind).toBe("measure");   // no check result: never trusted by default

    const adHocTile: InsightInfo = {
      ...revenueTile,
      id: "adhoc_sql_1",
      title: "Ad-hoc Margin Check",
      measure: null,
    };
    const liveSql = deriveTrustTier(adHocTile, pass);
    expect(liveSql.kind).toBe("live_sql");
    expect(liveSql.badgeText).toBe("Not yet checked");

    const checks = new Map([[revenueTile.measure!.id, pass]]);
    const { unmount } = render(
      <MeasureChecksContext.Provider value={checks}>
        <GlassBoxInspector item={revenueTile} data={revenueResult} />
      </MeasureChecksContext.Provider>,
    );
    const verifiedBadge = screen.getByTestId("glass-box-trust-tier-measure_rev_gb");
    expect(verifiedBadge).toHaveAttribute("data-trust-tier", "verified_measure");
    // it names what was checked and when (2 Dec, Toronto time)
    expect(verifiedBadge).toHaveTextContent("Trusted · matched the database in the nightly check, 2 Dec");
    unmount();

    render(<GlassBoxInspector item={revenueTile} data={revenueResult} />);
    expect(screen.getByTestId("glass-box-trust-tier-measure_rev_gb")).toHaveTextContent("Not yet checked");
  });

  it("escapes CSV cells safely (RFC-4180 quotes, commas, newlines, formula-injection) while preserving negative numbers", () => {
    expect(escapeCsvCell('Northstar, "West"')).toBe('"Northstar, ""West"""');
    expect(escapeCsvCell("Line 1\nLine 2")).toBe('"Line 1\nLine 2"');
    expect(escapeCsvCell("=CMD|' /C calc'!A0")).toBe("'=CMD|' /C calc'!A0");
    expect(escapeCsvCell("+1+1")).toBe("'+1+1");
    expect(escapeCsvCell("@SUM(A1:A2)")).toBe("'@SUM(A1:A2)");
    expect(escapeCsvCell("-1250.50")).toBe("-1250.50");
    expect(escapeCsvCell(-42.5)).toBe("-42.5");
    expect(escapeCsvCell(null)).toBe("");

    const csv = buildRecordsCsv(
      ["customer", "revenue", "note"],
      [
        ['Harbor, "East"', "145000.50", "=HYPERLINK(\"x\")"],
        ["Summit Goods", "-500.00", "Normal"],
      ],
    );
    expect(csv).toBe(
      'customer,revenue,note\r\n"Harbor, ""East""",145000.50,"\'=HYPERLINK(""x"")"\r\nSummit Goods,-500.00,Normal\r\n',
    );
    expect(csvDownloadFileName("Monthly revenue (CAD/USD)")).toBe("Monthly_revenue_CAD_USD.csv");
  });

  it("formats pipe-escaped Markdown tables and wires 1-click Download CSV + Copy Markdown inside GlassBoxInspector", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    const onDownloadCsv = vi.fn();

    const md = buildRecordsMarkdownTable(
      ["customer", "revenue"],
      [
        ["Northstar | West", "120000.00"],
        ["Harbor\nWholesale", "145000.50"],
      ],
    );
    expect(md).toContain("| customer | revenue |");
    expect(md).toContain("| --- | ---: |");
    expect(md).toContain("| Northstar \\| West | 120000.00 |");
    expect(md).toContain("| Harbor Wholesale | 145000.50 |");

    render(
      <GlassBoxInspector
        item={revenueTile}
        data={revenueResult}
        onDownloadCsv={onDownloadCsv}
      />,
    );

    // 1-click Download CSV exports non-internal columns instantly on client
    fireEvent.click(screen.getByTestId("glass-box-download-csv-measure_rev_gb"));
    expect(onDownloadCsv).toHaveBeenCalledTimes(1);
    const [csvPayload, fileName] = onDownloadCsv.mock.calls[0] as [string, string];
    expect(fileName).toBe("Monthly_revenue_invoiced.csv");
    expect(csvPayload).toContain("month,customer,revenue");
    expect(csvPayload).not.toContain("row_count");
    expect(csvPayload).toContain("Northstar Retail");
    expect(screen.getByTestId("glass-box-download-csv-measure_rev_gb")).toHaveTextContent("Downloaded");

    // 1-click Copy Markdown copies clean GFM table
    fireEvent.click(screen.getByTestId("glass-box-copy-md-measure_rev_gb"));
    await waitFor(() => expect(writeText).toHaveBeenCalledTimes(1));
    const copiedMd = writeText.mock.calls[0][0] as string;
    expect(copiedMd).toContain("| month | customer | revenue |");
    expect(copiedMd).toContain("| 2026-09-01 | Northstar Retail | 120000.00 |");
    expect(screen.getByTestId("glass-box-copy-md-measure_rev_gb")).toHaveTextContent("Copied table");
  });

  it("renders Active Filter / Predicate Transparency Strip with date window, entity slice, SQL filters, exclusions, and Reset filters", () => {
    const predicates = extractActivePredicates(revenueTile, revenueResult, {
      filtered: true,
      activeFilters: ["region = Canada"],
    });
    expect(predicates.some((p) => p.kind === "window" && p.value === "2026-09 to 2026-11")).toBe(true);
    expect(predicates.some((p) => p.kind === "entity" && p.value === "Finance")).toBe(true);
    expect(predicates.some((p) => p.kind === "filter" && p.value === "status = Posted")).toBe(true);
    expect(predicates.some((p) => p.kind === "filter" && p.value === "region = Canada")).toBe(true);
    expect(predicates.some((p) => p.kind === "exclusion" && p.value.includes("draft invoices"))).toBe(true);

    const onResetFilters = vi.fn();
    render(
      <GlassBoxInspector
        item={revenueTile}
        data={revenueResult}
        filtered
        activeFilters={["region = Canada"]}
        onResetFilters={onResetFilters}
      />,
    );

    const strip = screen.getByTestId("glass-box-predicates-measure_rev_gb");
    expect(strip).toHaveTextContent("Active filters & predicates");
    expect(strip).toHaveTextContent("Ad-hoc filter active");
    expect(strip).toHaveTextContent("2026-09 to 2026-11");
    expect(strip).toHaveTextContent("Finance");
    expect(strip).toHaveTextContent("status = Posted");
    expect(strip).toHaveTextContent("region = Canada");
    expect(strip).toHaveTextContent("4 draft invoices");

    fireEvent.click(screen.getByTestId("glass-box-reset-filters-measure_rev_gb"));
    expect(onResetFilters).toHaveBeenCalledTimes(1);
  });
});

describe("Wave 5C Databricks Genie Parity: Inspect SQL Self-Verification, Editable Inline Filters & Feedback Loop", () => {
  it("states what the definition leaves out as a plain fact, never as a warning or a pass/check score (owner 12-02)", () => {
    render(<GlassBoxInspector item={revenueTile} data={revenueResult} headlineValue={180000} />);
    const panel = screen.getByTestId("glass-box-inspector-measure_rev_gb");
    expect(screen.queryByTestId("glass-box-inspect-measure_rev_gb")).toBeNull();
    expect(panel).not.toHaveTextContent(/Passed|Check \d\/\d|Nulls & currency/);
    const left = screen.queryByTestId("glass-box-excluded-measure_rev_gb");
    if (left) {
      expect(left).toHaveTextContent(/^Left out by definition: /);
      expect(left.className).not.toMatch(/warn|late/);
    }
  });

  it("an empty tile and a definition-less tile name source views only to an owner/Team reader", () => {
    const empty: InsightResult = { ...revenueResult, rows: [], row_count: 0 };
    const bare = { ...revenueTile, about: "", measure: null } as InsightInfo;
    expect(deriveGlassBoxScope(bare, { ...revenueResult, about: "" } as InsightResult).formula).not.toContain("biz.");
    expect(deriveGlassBoxScope(bare, { ...revenueResult, about: "" } as InsightResult, { advanced: true }).formula).toContain("biz.bc_sales_invoices");
    const { unmount } = render(<EmptyChartNotice item={revenueTile} data={empty} />);
    expect(screen.getByTestId(`empty-chart-notice-${revenueTile.id}`)).not.toHaveTextContent("biz.");
    unmount();
    render(<EmptyChartNotice item={revenueTile} data={empty} advanced />);
    expect(screen.getByTestId(`empty-chart-notice-${revenueTile.id}`)).toHaveTextContent("Checked biz.bc_sales_invoices");
  });

  it("supports Editable Inline Filter Pills (Last 30d/90d/YTD/All + CAD/USD display) and Apply in Ask / Re-run handoff", () => {
    const onApplyInlineFilters = vi.fn();
    render(
      <GlassBoxInspector
        item={revenueTile}
        data={revenueResultFx}
        headlineValue={180000}
        onApplyInlineFilters={onApplyInlineFilters}
      />,
    );

    // Select Last 90d window and CAD currency display
    fireEvent.click(screen.getByTestId("glass-box-filter-window-measure_rev_gb-90d"));
    fireEvent.click(screen.getByTestId("glass-box-filter-currency-measure_rev_gb-CAD"));

    expect(screen.getByTestId("glass-box-filter-window-measure_rev_gb-90d")).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByTestId("glass-box-filter-currency-measure_rev_gb-CAD")).toHaveAttribute("aria-pressed", "true");

    // Currency badge switches to CAD conversion preview
    expect(screen.getByTestId("glass-box-currency-measure_rev_gb")).toHaveTextContent("CAD");

    // Apply in Ask link carries updated window and currency context
    const askHref = decodeURIComponent(screen.getByTestId("glass-box-apply-ask-measure_rev_gb").getAttribute("href") ?? "");
    expect(askHref).toContain("window: Last 90d");
    expect(askHref).toContain("currency: CAD");

    // Re-run button invokes callback with edited filter selection
    fireEvent.click(screen.getByTestId("glass-box-apply-rerun-measure_rev_gb"));
    expect(onApplyInlineFilters).toHaveBeenCalledWith(
      expect.objectContaining({
        windowFilter: "90d",
        currencyDisplay: "CAD",
      }),
    );
  });

  it("wires Databricks-style Accurate / Fix it / Request review feedback loop to /api/feedback/note and Benchmarks storage", async () => {
    render(<GlassBoxInspector item={revenueTile} data={revenueResult} headlineValue={180000} />);

    // 1. Accurate button
    fireEvent.click(screen.getByTestId("glass-box-fb-accurate-measure_rev_gb"));
    await waitFor(() => expect(sendNoteFeedbackMock).toHaveBeenCalledTimes(1));
    expect(sendNoteFeedbackMock.mock.calls[0][0].note).toContain("[Accurate]");
    expect(screen.getByTestId("glass-box-fb-status-measure_rev_gb")).toHaveTextContent("Marked accurate");
    const afterAccurate = JSON.parse(window.localStorage.getItem("plx.insights.benchmarks.v2") || "{}");
    expect(afterAccurate.verdicts?.measure_check_rev_gb?.status).toBe("verified");

    // 2. Fix it with 1-line reason
    fireEvent.click(screen.getByTestId("glass-box-fb-fix-measure_rev_gb"));
    fireEvent.change(screen.getByTestId("glass-box-fb-reason-measure_rev_gb"), {
      target: { value: "Missing credit memos from November" },
    });
    fireEvent.click(screen.getByTestId("glass-box-fb-submit-measure_rev_gb"));
    await waitFor(() => expect(sendNoteFeedbackMock).toHaveBeenCalledTimes(2));
    expect(sendNoteFeedbackMock.mock.calls[1][0].note).toContain("[Fix it]");
    expect(sendNoteFeedbackMock.mock.calls[1][0].note).toContain("Missing credit memos from November");
    const afterFix = JSON.parse(window.localStorage.getItem("plx.insights.benchmarks.v2") || "{}");
    expect(afterFix.verdicts?.measure_check_rev_gb?.status).toBe("flagged");

    // 3. Request review
    fireEvent.click(screen.getByTestId("glass-box-fb-review-measure_rev_gb"));
    fireEvent.click(screen.getByTestId("glass-box-fb-submit-measure_rev_gb"));
    await waitFor(() => expect(sendNoteFeedbackMock).toHaveBeenCalledTimes(3));
    expect(sendNoteFeedbackMock.mock.calls[2][0].note).toContain("[Request review]");
  });
});

describe("the tier on a card's face (fails closed)", () => {
  const pass = { status: "trusted" as const, why: "Matched.", checked_at: "2026-12-02T06:20:00Z" };
  it("one wording everywhere; the face shows only what a check said, and opens How it's calculated", async () => {
    const { trustWords, TrustFaceLine, excludedNotes } = await import("./glass-box-inspector");
    expect(trustWords(revenueTile, pass)).toMatchObject({ label: "Trusted", note: "matched the database in the nightly check, 2 Dec" });
    expect(trustWords(revenueTile).label).toBe("Not yet checked");
    expect(trustWords(revenueTile, { status: "not_verified", why: "x", result: "not_checked" }).label).toBe("Not yet checked");
    expect(trustWords(revenueTile, { status: "not_verified", why: "x", result: "differs" }).label).toBe("Differs from the nightly check");
    // a custom query is never Trusted, whatever the check map says
    expect(trustWords({ ...revenueTile, measure: undefined }, pass).label).toBe("Not yet checked");

    const onOpen = vi.fn();
    const face = (checked?: typeof pass | { status: "not_verified"; why: string; result: "differs" | "not_checked" }) =>
      render(
        <MeasureChecksContext.Provider value={new Map(checked ? [[revenueTile.measure!.id, checked]] : [])}>
          <TrustFaceLine item={revenueTile} onOpen={onOpen} />
        </MeasureChecksContext.Provider>,
      );
    let r = face();
    expect(screen.queryByTestId("trust-face-measure_rev_gb")).toBeNull();
    r.unmount();
    r = face({ status: "not_verified", why: "x", result: "not_checked" as const });
    expect(screen.queryByTestId("trust-face-measure_rev_gb")).toBeNull();
    r.unmount();
    r = face({ status: "not_verified", why: "x", result: "differs" as const });
    expect(screen.getByTestId("trust-face-measure_rev_gb")).toHaveTextContent("Differs from the nightly check");
    r.unmount();
    face(pass);
    // trusted is a quiet mark on the face: its words are its accessible name, never a line of text
    expect(screen.getByTestId("trust-face-measure_rev_gb")).toHaveAccessibleName("Trusted · matched the database in the nightly check, 2 Dec");
    expect(screen.getByTestId("trust-face-measure_rev_gb")).toHaveTextContent("");
    fireEvent.click(screen.getByTestId("trust-face-measure_rev_gb"));
    expect(onOpen).toHaveBeenCalledOnce();
    expect(excludedNotes([
      { parameter: "a", says: "orders held only in FileMaker", n: 587 },
      { parameter: "b", says: "FileMaker order-entry forms", n: 0 },
      { parameter: "c", says: "quotes", n: null, why: "too slow" },
    ])).toEqual([
      { parameter: "a", text: "587 orders held only in FileMaker are not counted" },
      { parameter: "c", text: "Not included: quotes (too slow)" },
    ]);
  });
});
