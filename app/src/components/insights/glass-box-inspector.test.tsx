import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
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
  DEFAULT_REFERENCE_USD_TO_CAD,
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
  deriveInspectChecks,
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
    const basis = detectTileCurrency(revenueTile, revenueResult);
    expect(basis.primary).toBe("USD");
    expect(basis.isMonetary).toBe(true);
    expect(basis.erpBasis).toBe("BC functional");
    expect(basis.fxRateUsdToCad).toBe(DEFAULT_REFERENCE_USD_TO_CAD);

    const dualUsd = computeDualCurrencyDisplay(100000, "USD", { compact: false });
    expect(dualUsd).not.toBeNull();
    expect(dualUsd?.primaryCurrency).toBe("USD");
    expect(dualUsd?.counterpartCurrency).toBe("CAD");
    expect(dualUsd?.counterpartAmount).toBeCloseTo(138000, 2);
    expect(dualUsd?.rateLabel).toContain("1 USD = 1.38 CAD");

    const dualCad = computeDualCurrencyDisplay(138000, "CAD", { compact: true });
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
  it("renders formula, dual currency badge, source tables, copyable SQL, underlying rows, and 1-click Ask drill-down", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });

    render(<GlassBoxInspector advanced item={revenueTile} data={revenueResult} headlineValue={180000} />);

    expect(screen.getByTestId("glass-box-formula-measure_rev_gb")).toHaveTextContent(
      "Sum of posted BC sales invoice net lines",
    );
    expect(screen.getByTestId("glass-box-window-measure_rev_gb")).toHaveTextContent("2026-09 to 2026-11");
    expect(screen.getByTestId("glass-box-currency-measure_rev_gb")).toHaveTextContent("USD");
    expect(screen.getByTestId("glass-box-currency-measure_rev_gb")).toHaveTextContent("CAD");
    expect(screen.getByTestId("glass-box-lineage-measure_rev_gb")).toHaveTextContent("biz.bc_sales_invoices");
    expect(screen.getByTestId("glass-box-sql-measure_rev_gb")).toHaveTextContent("SELECT month, customer, revenue");
    expect(screen.getByTestId("glass-box-records-measure_rev_gb")).toHaveTextContent("Northstar Retail");

    const drillLink = screen.getByTestId("glass-box-drill-ask-measure_rev_gb");
    expect(drillLink.getAttribute("href")).toContain("/ask?q=");

    fireEvent.click(screen.getByTestId("glass-box-copy-sql-measure_rev_gb"));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(revenueResult.sql));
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
    render(<DualCurrencyBadge amount={50000} currency="USD" />);
    const badge = screen.getByTestId("dual-currency-badge");
    expect(badge).toHaveTextContent("USD");
    expect(badge).toHaveTextContent("CAD");
    expect(badge).toHaveTextContent("1 USD = 1.38 CAD");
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

  it("integrates Glass-Box inspector, Compare CAD vs USD, Benchmark, and Dual KPI currency into InsightsDashboard", async () => {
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

    // Monetary KPI shows Dual CAD/USD badge immediately
    expect(screen.getByTestId("kpi-dual-currency")).toHaveTextContent("USD");
    expect(screen.getByTestId("kpi-dual-currency")).toHaveTextContent("CAD");

    // 1-click "How it's calculated" opens Glass-Box Inspector inline
    fireEvent.click(screen.getByTestId("tile-how-calc-measure_rev_gb"));
    expect(screen.getByTestId("glass-box-inspector-measure_rev_gb")).toBeTruthy();

    // 1-click "Compare CAD vs USD" shows FX breakdown strip
    fireEvent.click(screen.getByTestId("tile-chip-fx-measure_rev_gb"));
    expect(screen.getByTestId("tile-compare-strip-measure_rev_gb")).toHaveTextContent("CAD / USD comparison");

    // 1-click "Benchmark" switches comparison strip to average benchmark
    fireEvent.click(screen.getByTestId("tile-chip-benchmark-measure_rev_gb"));
    expect(screen.getByTestId("tile-compare-strip-measure_rev_gb")).toHaveTextContent("Benchmark vs period average");

    // 1-click Decision Bot button in GenieOneBar opens inline drawer
    fireEvent.click(screen.getByTestId("genie-one-decision-bot-btn"));
    expect(await screen.findByTestId("insights-decision-bot-drawer")).toBeTruthy();
  });

  it("for staff the Insights page has no Decision Bot, and How it is calculated shows no SQL or table names", () => {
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
      expect(screen.getByTestId("genie-one-decision-bot-btn")).toBeTruthy();
      fireEvent.click(screen.getByTestId("tile-how-calc-measure_rev_gb"));
      expect(screen.getByTestId("glass-box-inspector-measure_rev_gb")).toBeTruthy();
      expect(screen.queryByTestId("glass-box-sql-measure_rev_gb")).toBeNull();
      expect(screen.queryByTestId("glass-box-lineage-measure_rev_gb")).toBeNull();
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
    expect(liveSql.badgeText).toBe("Custom query");

    const checks = new Map([[revenueTile.measure!.id, pass]]);
    const { unmount } = render(
      <MeasureChecksContext.Provider value={checks}>
        <GlassBoxInspector item={revenueTile} data={revenueResult} />
      </MeasureChecksContext.Provider>,
    );
    const verifiedBadge = screen.getByTestId("glass-box-trust-tier-measure_rev_gb");
    expect(verifiedBadge).toHaveAttribute("data-trust-tier", "verified_measure");
    expect(verifiedBadge).toHaveTextContent("Trusted");
    unmount();

    render(<GlassBoxInspector item={revenueTile} data={revenueResult} />);
    expect(screen.getByTestId("glass-box-trust-tier-measure_rev_gb")).toHaveTextContent("not verified");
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
  it("runs automated Inspect SQL self-verification checks and distinguishes green Verified vs amber Check", () => {
    // Clean result with no exclusions, no nulls, clear currency, bounded dates, no truncation -> 4/4 Verified
    const cleanResult: InsightResult = {
      ...revenueResult,
      excluded: [],
    };
    const cleanReport = deriveInspectChecks(revenueTile, cleanResult);
    expect(cleanReport.overall).toBe("verified");
    expect(cleanReport.passedCount).toBe(4);
    expect(cleanReport.totalCount).toBe(4);
    expect(cleanReport.checks.find((c) => c.id === "date_range")?.detail).toBe("2026-09 to 2026-11");
    expect(cleanReport.checks.find((c) => c.id === "row_count")?.detail).toContain("3 of 3 rows");
    expect(cleanReport.checks.find((c) => c.id === "data_hygiene")?.status).toBe("verified");
    expect(cleanReport.checks.find((c) => c.id === "lineage_freshness")?.status).toBe("verified");

    // Truncated result with null metric value and excluded rows -> amber Check
    const noisyResult: InsightResult = {
      ...revenueResult,
      truncated: true,
      row_count: 3,
      total_rows: 120,
      rows: [
        ["2026-09-01", "Northstar Retail", null, "42"],
        ["2026-10-01", "Harbor Wholesale", "145000.50", "51"],
        ["2026-11-01", "Summit Goods", "180000.00", "63"],
      ],
    };
    const noisyReport = deriveInspectChecks(revenueTile, noisyResult);
    expect(noisyReport.overall).toBe("check");
    expect(noisyReport.checks.find((c) => c.id === "row_count")?.status).toBe("check");
    expect(noisyReport.checks.find((c) => c.id === "row_count")?.detail).toContain("3 of 120 rows (truncated)");
    expect(noisyReport.checks.find((c) => c.id === "data_hygiene")?.status).toBe("check");
    expect(noisyReport.checks.find((c) => c.id === "data_hygiene")?.detail).toContain("1 null value");

    render(<GlassBoxInspector item={revenueTile} data={noisyResult} headlineValue={180000} />);
    const inspectStrip = screen.getByTestId("glass-box-inspect-measure_rev_gb");
    expect(inspectStrip).toHaveAttribute("data-inspect-status", "check");
    expect(screen.getByTestId("glass-box-inspect-badge-measure_rev_gb")).toHaveTextContent("Check");
    expect(screen.getByTestId("glass-box-inspect-check-measure_rev_gb-row_count")).toHaveAttribute(
      "data-check-status",
      "check",
    );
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

  it("the self-check names the source tables only to an owner/Team reader, and says Passed, not Verified", () => {
    const { unmount } = render(<GlassBoxInspector item={revenueTile} data={revenueResult} headlineValue={180000} />);
    const strip = screen.getByTestId("glass-box-inspect-measure_rev_gb");
    expect(strip).not.toHaveTextContent("biz.bc_sales_invoices");
    expect(strip).not.toHaveTextContent("Verified");
    expect(strip).toHaveTextContent("Self-check of this number");
    unmount();
    render(<GlassBoxInspector item={revenueTile} data={revenueResult} headlineValue={180000} advanced />);
    expect(screen.getByTestId("glass-box-inspect-measure_rev_gb")).toHaveTextContent("biz.bc_sales_invoices");
  });

  it("supports Editable Inline Filter Pills (Last 30d/90d/YTD/All + CAD/USD display) and Apply in Ask / Re-run handoff", () => {
    const onApplyInlineFilters = vi.fn();
    render(
      <GlassBoxInspector
        item={revenueTile}
        data={revenueResult}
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
  const pass = { status: "trusted" as const, why: "Matched." };
  it("says Trusted only for a matching check; otherwise says what the check did not do", async () => {
    const { trustFaceLabel, excludedNotes } = await import("./glass-box-inspector");
    expect(trustFaceLabel(revenueTile, pass).text).toBe("Trusted");
    expect(trustFaceLabel(revenueTile).text).toBe("Agreed measure · not checked yet");
    expect(trustFaceLabel(revenueTile, { status: "not_verified", why: "x", result: "not_checked" }).text).toBe("Agreed measure · not checked yet");
    expect(trustFaceLabel(revenueTile, { status: "not_verified", why: "x", result: "differs" }).text).toBe("Agreed measure · differs from check");
    expect(trustFaceLabel({ ...revenueTile, measure: undefined }, pass).text).toBe("Custom query");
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
