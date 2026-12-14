import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

const readStatement = vi.fn();
const proposeMeasureCandidate = vi.fn();
let ownerReader = true;
let opsReader = true;
vi.mock("@/components/auth", () => ({
  useAuth: () => ({ state: { status: "signed-in", config: { mode: "local" }, me: { principal: "employee:o1", owner: ownerReader, ops_reader: opsReader } } }),
}));
vi.mock("@/lib/api", () => ({
  readStatement: (...a: unknown[]) => readStatement(...a),
  saveInsight: vi.fn(),
  proposeMeasureCandidate: (...a: unknown[]) => proposeMeasureCandidate(...a),
}));
import { AnswerCharts, ANSWER_BARS, checkedLine, firstBars, withoutChartBlocks, type AskChart } from "./answer-chart";
import { ChartView, chartNotes, orderedAxis, rankingForm } from "./charts/chart-view";
import { displayNames } from "@/lib/plain-working";
import { PALETTE, axisLabels, conversion, dateLabel, extent, human, ramp, short, ticks, waterfall } from "./charts/scale";
import { panelGrid, wrap } from "./charts/export";

const bars: AskChart = {
  kind: "bar",
  title: "Invoiced by currency",
  x: "currency",
  labels: ["CAD", "USD"],
  series: [{ name: "total", values: [703058.44, 701688.25] }],
  as_of: "2026-11-17T22:00:00+00:00",
};
const people = { x: "person", labels: ["Ann", "Bob", "Cy"] };
const marks = (svg: Element, tag: string) => Array.from(svg.querySelectorAll(tag)).filter((n) => !n.hasAttribute("data-hover"));

function drawn(chart: AskChart) {
  render(<AnswerCharts charts={[chart]} />);
  return screen.getByRole("img", { name: chart.title });
}

describe("answer charts", () => {
  it("draws a single bar as a bar, not a slab across the plot", () => {
    const svg = drawn({ ...bars, title: "One person", labels: ["Diane"], series: [{ name: "hours", values: [48] }] });
    const [bar] = marks(svg, "rect");
    expect(Number(bar.getAttribute("width"))).toBeLessThanOrEqual(56);
  });
  it("draws a chart at the width of a phone screen, so its labels are not shrunk to a third", () => {
    const rect = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({ width: 370, height: 300, x: 0, y: 0, top: 0, left: 0, right: 370, bottom: 300, toJSON: () => ({}) });
    try {
      const svg = drawn({ ...bars, title: "On a phone" });
      expect(svg.getAttribute("viewBox")?.split(" ")[2]).toBe("370");
    } finally { rect.mockRestore(); }
  });
  it("keeps the full drawing width where there is room", () => {
    const svg = drawn({ ...bars, title: "On a desktop" });
    expect(svg.getAttribute("viewBox")?.split(" ")[2]).toBe("640");
  });
  it("names a series by its amount as an amount", () => {
    expect(human("214417.98")).toBe("214,417.98");
  });
  it("draws one bar per label from the result's own values, titled, with its as-of", () => {
    const svg = drawn(bars);
    expect(screen.getByText("Invoiced by currency")).toBeTruthy();
    expect(marks(svg, "rect")).toHaveLength(2);
    expect(svg.textContent).toContain("CAD");
    expect(screen.getByText(/As of/)).toBeTruthy();
  });

  it("many people: a ranking of sideways bars, each name whole on its own row, never slanted (12-05 r3)", () => {
    const labels = Array.from({ length: 30 }, (_, i) => `Vanessa Bandiera-Long ${i}`.slice(0, 20 + (i % 3)));
    const svg = drawn({ ...bars, title: "Work per person", x: "person", labels, series: [{ name: "sent", values: labels.map((_, i) => 30 - i) }] });
    expect(svg.querySelectorAll("text[transform]")).toHaveLength(0);
    expect(svg.querySelectorAll("rect.chart-bar-h").length).toBeGreaterThanOrEqual(10);   // the first bars; "show all" draws the rest
    for (const t of Array.from(svg.querySelectorAll("text"))) expect(t.textContent).not.toContain("…");
  });

  it("a ranking with a second measure: sorted sideways bars and a small chart of its own, never a line across categories", () => {
    const sup = { ...people, title: "Late POs", kind: "combo" as const, labels: ["Multi-Mold Plastics INC", "P.R. Resources (CAD)", "Ningbo Passen Packaging Co"],
      series: [{ name: "late_pos", values: [5, 4, 3] }, { name: "avg_days_late", values: [1.4, 6.2, 92.3], axis: "right" as const }] };
    render(<ChartView chart={sup} />);
    expect(document.querySelectorAll("polyline")).toHaveLength(0);
    expect(document.querySelectorAll("[data-chart-kind] svg").length).toBe(2);   // one small chart per measure
    expect(document.body.textContent).toContain("P.R. Resources");
    expect(document.body.textContent).not.toContain("(CAD)");                   // the currency code is not part of the name
    expect(document.body.textContent).not.toMatch(/scale on the right/i);
    expect(rankingForm(sup).panels?.[0].labels).toEqual(sup.labels);           // already in order of the first measure
    expect(orderedAxis(["2026-01", "2026-02"]) && orderedAxis(["Jan 2026", "Feb 2026"]) && !orderedAxis(sup.labels)).toBe(true);
    expect(displayNames(["A (CAD)", "B (USD)", "C (EFT)"])).toEqual(["A", "B", "C (EFT)"]);
    expect(displayNames(["X (CAD)", "X (USD)"])).toEqual(["X (CAD)", "X (USD)"]);   // two accounts of one name keep theirs
  });

  it("hover shows the exact values at that label", () => {
    const svg = drawn({ ...bars, currency: "CAD" });
    fireEvent.mouseMove(svg.querySelectorAll("[data-hover]")[1]);
    const tip = screen.getByRole("tooltip");
    expect(tip.textContent).toContain("USD");
    expect(tip.textContent).toContain("701,688.25 CAD");
  });

  it("stacks, groups and lays bars sideways", () => {
    const two = { ...people, title: "Stacked", kind: "bar" as const, series: [{ name: "a", values: [1, 2, 3] }, { name: "b", values: [4, null, 6] }] };
    const svg = drawn({ ...two, spec: { kind: "bar", x: "person", y: ["a", "b"], stacked: true, horizontal: true } });
    expect(marks(svg, "rect")).toHaveLength(5);   // a null is no bar
    expect(screen.getByText("A")).toBeTruthy();   // a legend for two series
  });

  it("draws a line, an area, a combo's right axis and a waterfall's total", () => {
    // a line only over an ordered axis (time): over people it would join unrelated names
    const months = { x: "month", labels: ["2026-01", "2026-02", "2026-03"] };
    const line = drawn({ ...months, title: "L", kind: "line", series: [{ name: "v", values: [1, null, 3] }] });
    expect(line.querySelector("polyline")?.getAttribute("points")?.split(" ")).toHaveLength(2);
    const combo = drawn({ ...months, title: "C", kind: "combo", series: [{ name: "mail", values: [5, 6, 7] }, { name: "share", values: [0.1, 0.5, 0.9], axis: "right" }] });
    expect(marks(combo, "rect")).toHaveLength(3);
    expect(combo.querySelectorAll("polyline")).toHaveLength(1);
    expect(screen.getByText(/share \(scale on the right\)/i)).toBeTruthy();
    const fall = drawn({ ...people, title: "W", kind: "waterfall", series: [{ name: "change", values: [10, -4, 3] }] });
    expect(marks(fall, "rect")).toHaveLength(4);
    expect(fall.textContent).toContain("Total");
  });

  it("draws pie and donut shares of every slice, a scatter with its trend and r", () => {
    const pie = drawn({ ...people, title: "Share", kind: "donut", series: [{ name: "v", values: [2, 1, 1] }] });
    expect(pie.querySelectorAll("path")).toHaveLength(3);
    expect(pie.textContent).toContain("50%");
    expect(pie.textContent).toContain("total");
    const sc = drawn({ ...people, title: "S", kind: "scatter", xs: [1, 2, 3], series: [{ name: "y", values: [2, 4, 6] }], trend: { slope: 2, intercept: 0, r: 1, n: 3 } });
    expect(sc.querySelectorAll("circle")).toHaveLength(3);
    expect(sc.querySelectorAll("line[stroke-dasharray]")).toHaveLength(1);
    expect(screen.getByText(/r = 1.00 over 3 points/)).toBeTruthy();
    expect(screen.getByText(/does not show one causes the other/)).toBeTruthy();
  });

  it("colours a heatmap's cells and a table's values; KPI tiles show the last row and its change", () => {
    const heat = drawn({ x: "week", labels: ["w1", "w2"], title: "H", kind: "heatmap", series: [{ name: "Ops", values: [1, 9] }, { name: "QA", values: [5, null] }] });
    const fills = marks(heat, "rect").map((r) => r.getAttribute("fill"));
    expect(new Set(fills).size).toBeGreaterThan(2);
    // cells wide enough carry their number on the cell, not only on hover
    expect(marks(heat, "text").map((t) => t.textContent)).toEqual(expect.arrayContaining(["1", "9", "5"]));
    render(<AnswerCharts charts={[{ ...people, title: "T", kind: "table", series: [{ name: "v", values: [1, 5, 9] }] }]} />);
    const cell = Array.from(screen.getByRole("table").querySelectorAll("td")).find((td) => td.textContent === "9");
    expect(cell?.getAttribute("style")).toContain("background");
    render(<AnswerCharts charts={[{ x: "week", labels: ["w1", "w2", "w3"], title: "K", kind: "kpi", series: [{ name: "orders", values: [10, 12, 15] }] }]} />);
    const tile = screen.getByTestId("kpi-tile");
    expect(tile.textContent).toContain("15");
    expect(tile.textContent).toContain("▲ 3 (+25%), w3 vs w2");
  });

  it("a funnel says what its percentages are of", () => {
    expect(chartNotes({ ...people, title: "F", kind: "funnel", series: [{ name: "n", values: [10, 5, 2] }] })).toContain("Each percentage is of the step before.");
  });

  it("says how many rows had no value, one or many", () => {
    const chart: AskChart = { ...people, title: "S", kind: "bar", series: [{ name: "n", values: [1, 2, 3] }] };
    expect(chartNotes({ ...chart, skipped: 1 })).toContain("1 row has no value and is not counted.");
    expect(chartNotes({ ...chart, skipped: 3 })).toContain("3 rows have no value and are not counted.");
  });

  it("a chart with one series says what its axes are", () => {
    render(<AnswerCharts charts={[{ ...bars, series: [{ name: "invoiced_cad", values: [1, 2] }] }]} />);
    expect(screen.getByTestId("axis-caption").textContent).toBe("Invoiced CAD");
    cleanup();
    render(<AnswerCharts charts={[{ ...people, title: "S", kind: "scatter", xs: [1, 2, 3], series: [{ name: "invoiced_cad", values: [5, 6, 7] }] }]} />);
    expect(screen.getByTestId("axis-caption").textContent).toBe("Each dot is one row: person along the bottom, invoiced cad up the side. Point at a dot for its name.");
  });

  it("a donut faceted by currency draws one donut per currency", () => {
    const { container } = render(<AnswerCharts charts={[{ x: "t", labels: [], title: "DC", kind: "donut", series: [], spec: { kind: "donut", x: "t", y: ["revenue"], facet: "currency" },
      panels: [{ title: "CAD", labels: ["Item", "Misc"], series: [{ name: "revenue", values: [90, 10] }] },
        { title: "USD", labels: ["Item", "Misc"], series: [{ name: "revenue", values: [19, 1] }] }] } as AskChart]} />);
    expect(container.querySelectorAll('path[stroke-width="1.5"]')).toHaveLength(4);
    expect(screen.getByText("CAD")).toBeTruthy();
    expect(screen.getByText("USD")).toBeTruthy();
  });

  it("KPI tiles faceted by a 3-letter site code keep the chart's currency", () => {
    render(<AnswerCharts charts={[{ x: "month", labels: [], title: "KS", kind: "kpi", series: [], currency: "CAD", spec: { kind: "kpi", x: "month", y: ["revenue"], facet: "site" },
      panels: [{ title: "CAN", labels: ["Oct", "Nov"], series: [{ name: "revenue", values: [10, 12] }] },
        { title: "USA", labels: ["Oct", "Nov"], series: [{ name: "revenue", values: [7, 5] }] }] } as AskChart]} />);
    const tiles = screen.getAllByTestId("kpi-tile");
    expect(tiles[0].textContent).toContain("CAD");
    expect(tiles[0].textContent).not.toContain("CAN");
    expect(tiles[1].textContent).not.toContain("USA");
  });

  it("KPI tiles faceted by currency: one set per currency, each in its own code", () => {
    render(<AnswerCharts charts={[{ x: "month", labels: [], title: "KC", kind: "kpi", series: [], spec: { kind: "kpi", x: "month", y: ["revenue"], facet: "currency" },
      panels: [{ title: "CAD", labels: ["Oct", "Nov"], series: [{ name: "revenue", values: [10, 12] }] },
        { title: "USD", labels: ["Oct", "Nov"], series: [{ name: "revenue", values: [7, 5] }] }] } as AskChart]} />);
    const tiles = screen.getAllByTestId("kpi-tile");
    expect(tiles).toHaveLength(2);
    expect(tiles[0].textContent).toContain("12");
    expect(tiles[0].textContent).toContain("CAD");
    expect(tiles[1].textContent).toContain("USD");
  });

  it("small multiples save as one PNG: two panels across, each under its title", () => {
    const one = panelGrid([{ width: 640, height: 300 }]);
    expect(one).toEqual({ width: 640, height: 300, cells: [{ x: 0, y: 0, width: 640, height: 300 }] });
    const three = panelGrid([{ width: 320, height: 170 }, { width: 320, height: 170 }, { width: 320, height: 170 }], 18);
    expect(three.width).toBe(656);
    expect(three.height).toBe(392);
    expect(three.cells.map((c) => [c.x, c.y])).toEqual([[0, 18], [336, 18], [0, 222]]);
  });

  it("a PNG's notes wrap at the drawing's width and keep every word", () => {
    const text = "Drawn from 150 rows of a query read as you. Fitted line: r = 0.47 over 150 points.";
    const lines = wrap(text, 120, (s) => s.length * 6);
    expect(lines.every((l) => l.length * 6 <= 120 || !l.includes(" "))).toBe(true);
    expect(lines.join(" ")).toBe(text);
  });

  it("a KPI compares by place on the axis and names a period not over yet", () => {
    render(<AnswerCharts charts={[{ x: "month", labels: ["2026-09", "2026-10", "2026-11"], title: "K", kind: "kpi", as_of: "2026-11-18T22:00:00+00:00", open_period: "2026-11", series: [{ name: "orders", values: [197, null, 197] }] }]} />);
    expect(screen.getByTestId("kpi-tile").textContent).toContain("▲ 0 (+0%), Nov 2026 so far vs Sep 2026");
    expect(screen.getByText("Nov 2026 is still in progress, so its figures are partial.")).toBeTruthy();
  });

  it("draws a waterfall per panel on one scale of running totals", () => {
    const chart: AskChart = { ...people, title: "WF", kind: "waterfall", labels: [], series: [], rows: 4, shown: 4,
      panels: [{ title: "CAD", labels: ["a", "b"], series: [{ name: "change", values: [10, -4] }] }, { title: "USD", labels: ["c"], series: [{ name: "change", values: [-7] }] }] };
    const { container } = render(<AnswerCharts charts={[chart]} />);
    expect(screen.getAllByRole("img", { name: "WF" })).toHaveLength(2);
    expect(container.textContent).toContain("Total");
    expect(container.querySelectorAll("rect").length).toBeGreaterThanOrEqual(5);
  });

  it("draws small multiples on one scale and says what it leaves out", () => {
    const chart: AskChart = { ...people, title: "M", kind: "line", labels: [], series: [], rows: 140, shown: 60, omitted: 2, partial: true,
      panels: [{ title: "Ops", labels: ["a", "b"], series: [{ name: "v", values: [1, 2] }] }, { title: "QA", labels: ["a", "b"], series: [{ name: "v", values: [3, 40] }] }] };
    render(<AnswerCharts charts={[chart]} />);
    expect(screen.getAllByRole("img", { name: "M" })).toHaveLength(2);
    expect(screen.getByText("QA")).toBeTruthy();
    const notes = chartNotes(chart).join(" ");
    expect(notes).toContain("Shows 60 of 140 rows");
    expect(notes).toContain("only its first rows");
    expect(notes).toContain("2 smaller series are not drawn");
  });

  it("panels by currency each get their own axis, and a horizontal bar chart names every row", () => {
    // 40,000 CAD beside 400,000 USD: on one axis the CAD bars would be a sliver
    const names = Array.from({ length: 30 }, (_, i) => `Customer ${i + 1}`);
    const chart: AskChart = { x: "customer", title: "Owed", kind: "bar", labels: [], series: [], spec: { kind: "bar", x: "customer", y: ["overdue"], facet: "currency", horizontal: true },
      panels: [{ title: "CAD", labels: names, series: [{ name: "overdue", values: names.map((_, i) => 40000 - i * 1000) }] },
        { title: "USD", labels: ["A", "B"], series: [{ name: "overdue", values: [400000, 300000] }] }] };
    render(<AnswerCharts charts={[chart]} />);
    const [cad] = screen.getAllByRole("img", { name: "Owed" });
    // every one of the 30 names is drawn, not every other
    for (const n of names) expect(cad.textContent).toContain(n);
    // the CAD panel's axis ends near its own 40,000, not the USD 400,000
    const ticksText = Array.from(cad.querySelectorAll("text")).map((t) => t.textContent);
    expect(ticksText).toContain("40k");
    expect(ticksText).not.toContain("400k");
  });

  it("offers the files and PNG under a chart in one Save menu", () => {
    render(<AnswerCharts charts={[bars]} />);
    // one control under the chart, not five
    expect(screen.getAllByText("Save as")).toHaveLength(1);
    expect(screen.queryAllByRole("button", { name: /^(PNG|Excel|PowerPoint|Word|PDF)$/ })).toHaveLength(0);
    fireEvent.click(screen.getByLabelText("Save the chart"));
    for (const name of ["Picture (PNG)", "Excel", "PowerPoint", "Word", "PDF", "CSV", "Copy data"]) expect(screen.getByRole("menuitem", { name })).toBeTruthy();
  });

  it("shows an inline click-to-ask drill chip when clicking a bar", () => {
    const svg = drawn(bars);
    fireEvent.click(svg.querySelectorAll("[data-hover]")[0]);
    const chip = screen.getByTestId("chart-drill-chip");
    expect(chip).toHaveTextContent("CAD");
    expect(screen.getByTestId("chart-drill-ask").getAttribute("href")).toContain("/ask?q=");
    fireEvent.click(screen.getByLabelText("Clear selected point"));
    expect(screen.queryByTestId("chart-drill-chip")).toBeNull();
  });

  it("writes dates on an axis the way the app does", () => {
    const now = new Date(2026, 10, 21);
    expect(dateLabel("2026-11-16", now)).toBe("16 Nov");
    expect(dateLabel("2025-12-29", now)).toBe("29 Dec 2025");
    expect(dateLabel("2026-11", now)).toBe("Nov 2026");
    // months drawn as their first days read as the months; a midnight timestamp is its day
    expect(axisLabels(["2026-10-01", "2026-11-01T00:00:00+00:00"], now)).toEqual(["Oct 2026", "Nov 2026"]);
    expect(axisLabels(["2026-11-16", "2026-11-23T00:00:00"], now)).toEqual(["16 Nov", "23 Nov"]);
    for (const other of ["Croda", "2026-13-01", "2026-W46", "50023359"]) expect(dateLabel(other, now)).toBe(other);
    expect(human("busiest_share_pct")).toBe("Busiest share %");
    // plain axis words: "Amount", never "Amt by aging bucket"
    expect(human("amt")).toBe("Amount");
    expect(human("qty_cad")).toBe("Quantity CAD");
  });

  it("draws nothing without charts", () => {
    const { container } = render(<AnswerCharts charts={[]} />);
    expect(container.innerHTML).toBe("");
  });

  it("hides a chart block the model is still streaming", () => {
    expect(withoutChartBlocks('Top 3.\n\n```chart\n{"type": "bar", "res')).toBe("Top 3.");
    expect(withoutChartBlocks('A.\n```chart\n{}\n```\nB.')).toBe("A.\n\nB.");
    expect(withoutChartBlocks('Figures as of 1 Dec.\n\n`chart {"type": "bar", "result": "sql://123"}`')).toBe("Figures as of 1 Dec.");
  });
});

describe("chart scales", () => {
  it("ticks always cover the largest value, from a round number", () => {
    for (const [lo, hi] of [[-7, 14], [0, 9.5], [0, 703058.44], [0, 1], [-3, -1]]) {
      const t = ticks(lo, hi);
      expect(t[0]).toBeLessThanOrEqual(lo);
      expect(t[t.length - 1]).toBeGreaterThanOrEqual(hi);
    }
    expect(short(1_250_000)).toBe("1.3M");
    expect(short(34_000)).toBe("34k");
  });
  it("stacked extents, waterfall totals and funnel conversions add up", () => {
    expect(extent([{ values: [1, -2] }, { values: [3, -4] }], true)).toEqual([-6, 4]);
    const w = waterfall([10, -4, 3]);
    expect(w[w.length - 1]).toEqual({ from: 0, to: 9, total: true });
    expect(conversion([100, 40, 10]).map((c) => c.ofPrev)).toEqual([null, 0.4, 0.25]);
  });
  it("one palette for light and dark, the ramp running low to high", () => {
    expect(PALETTE.light).toHaveLength(PALETTE.dark.length);
    expect(ramp(0, 0, 10, "light")).not.toBe(ramp(10, 0, 10, "light"));
  });
});

describe("an answer's bar chart of many names", () => {
  it("caps bar charts at top 12 by magnitude and shows all on toggle; a line keeps every point", () => {
    expect(ANSWER_BARS).toBe(12);
    for (const n of [1, 12, 98, 500]) {
      const labels = Array.from({ length: n }, (_, i) => `C${i}`);
      const bars = { kind: "bar", title: "t", labels, series: [{ name: "v", values: labels.map((_, i) => i) }] } as unknown as AskChart;
      const cut = firstBars(bars);
      expect(cut.labels).toHaveLength(Math.min(n, ANSWER_BARS));
      expect(cut.series[0].values).toHaveLength(Math.min(n, ANSWER_BARS));
      if (n > ANSWER_BARS) {
        // Highest-magnitude bar comes first (not the 0-value first index)
        expect(cut.labels[0]).toBe(`C${n - 1}`);
        expect(cut.series[0].values[0]).toBe(n - 1);
      }
      expect(firstBars({ ...bars, kind: "line" } as AskChart).labels).toHaveLength(n);
    }
    const bigLabels = Array.from({ length: 98 }, (_, i) => `Customer ${i + 1}`);
    const bigChart: AskChart = {
      kind: "bar",
      title: "Receivables by customer",
      x: "customer",
      labels: bigLabels,
      series: [{ name: "owed", values: bigLabels.map((_, i) => (i + 1) * 100) }],
      as_of: null,
    };
    render(<AnswerCharts charts={[bigChart]} />);
    expect(screen.getByText(/Showing top 12 of 98/)).toBeInTheDocument();
    expect(screen.getByTestId("chart-all")).toHaveTextContent("Show all 98");
    cleanup();
  });
});

describe("the work behind a chart", () => {
  const read = (rows: (string | null)[][]) => ({ sql: "SELECT currency, total FROM v WHERE x", columns: ["currency", "total"], rows, row_count: rows.length, truncated: false, read_at: "2026-11-24T20:00:00+00:00",
    work: { views: ["sales_invoices"], more_filters: 0, filters: [{ index: 0, text: "status = 'posted'" }] } });
  it("checkedLine: says the rows read now add up to the chart, and says when they do not or cannot be compared", () => {
    expect(checkedLine(bars, read([["CAD", "703058.44"], ["USD", "701688.25"]])).ok).toBe(true);
    const off = checkedLine(bars, read([["CAD", "703058.44"], ["USD", "1.00"]]));
    expect(off.ok).toBe(false);
    expect(off.says).toContain("reads 703,059.44 now");
    expect(checkedLine(bars, read([["CAD", "1"]])).ok).toBeNull();                    // other points: not compared
    expect(checkedLine({ ...bars, series: [{ name: "other", values: [1, 2] }] }, read([["a", "1"], ["b", "2"]])).ok).toBeNull();
    expect(checkedLine(bars, { ...read([["CAD", "1"], ["USD", "2"]]), truncated: true }).ok).toBeNull();
  });
  it("opens to the statement read now: its views, its filters (one taken out reads again), the rows and the checked line", async () => {
    readStatement.mockReset().mockResolvedValueOnce(read([["CAD", "703058.44"], ["USD", "701688.25"]])).mockResolvedValueOnce(read([["CAD", "9"]]));
    render(<AnswerCharts charts={[{ ...bars, sql: "SELECT currency, total FROM v WHERE x" }]} question="invoiced by currency" />);
    fireEvent(screen.getByText("How this was worked out").closest("details")!, new Event("toggle"));
    (screen.getByText("How this was worked out").closest("details") as HTMLDetailsElement).open = true;
    fireEvent(screen.getByText("How this was worked out").closest("details")!, new Event("toggle"));
    await waitFor(() => expect(screen.getByTestId("chart-checked")).toHaveTextContent("Checked: Read again now: total adds up to 1,404,746.69"));
    expect(readStatement).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("chart-work")).toHaveTextContent("Reads sales_invoices");
    fireEvent.click(screen.getByRole("button", { name: "status = 'posted'" }));
    fireEvent.click(screen.getByRole("button", { name: "Take out" }));
    await waitFor(() => expect(screen.getByTestId("chart-filtered")).toHaveTextContent("Your filters (not saved): 1 rows"));
    expect(readStatement).toHaveBeenLastCalledWith("SELECT currency, total FROM v WHERE x", [{ index: 0, text: null }]);
    expect(screen.queryByTestId("chart-checked")).toBeNull();     // a changed read is not the chart's figures
  });
  it("shows staff the conditions in words, never a filter as the statement writes it (owner 12-09)", async () => {
    opsReader = false;
    try {
      readStatement.mockReset().mockResolvedValueOnce({ ...read([["CAD", "703058.44"], ["USD", "701688.25"]]), work: { views: ["biz.sales_invoices"], filters: [{ index: 0, text: "status = 'posted'" }], more_filters: 0, said: ["status is posted"] } });
      render(<AnswerCharts charts={[{ ...bars, sql: "SELECT currency, total FROM v WHERE x" }]} question="invoiced by currency" />);
      const details = screen.getByText("How this was worked out").closest("details") as HTMLDetailsElement;
      details.open = true;
      fireEvent(details, new Event("toggle"));
      await waitFor(() => expect(screen.getByTestId("chart-work")).toHaveTextContent("Reads Sales invoices"));
      expect(screen.getByTestId("chart-work")).toHaveTextContent("Where status is posted.");
      expect(screen.queryByRole("button", { name: "status = 'posted'" })).toBeNull();
      expect(document.body).not.toHaveTextContent(/status = 'posted'|biz\./);
    } finally {
      opsReader = true;
    }
  });
  it("allocates enough SVG height and left padding for rotated long person names without clipping", () => {
    const longNames = [
      "Alessia Montgomery-Clarke",
      "Tobias Van Der Berg",
      "Beatrice Okafor-Simmons",
      "Sophia Chen-Williams",
      "Stephanie MacAllister",
      "Kenneth Richardson",
      "Patricia Lindqvist",
      "Benjamin Kowalski",
      "Victoria Delacroix",
    ];
    const chart: AskChart = {
      kind: "bar",
      title: "Work sent per person",
      x: "person",
      labels: longNames,
      series: [{ name: "mail_sent", values: [90, 80, 70, 60, 50, 40, 30, 20, 10] }],
      as_of: null,
      sql: "SELECT 1",
    };
    render(<AnswerCharts charts={[chart]} />);
    const svg = screen.getByRole("img", { name: "Work sent per person" });
    const vb = (svg.getAttribute("viewBox") ?? "").split(/\s+/).map(Number);
    const svgHeight = vb[3];
    // long names across categories are a ranking: one row each, read whole, never slanted
    expect(svg.querySelectorAll("text[transform*='rotate(-45']")).toHaveLength(0);
    for (const name of longNames) expect(svg.textContent).toContain(name);
    expect(svgHeight).toBeGreaterThan(36 + longNames.length * 20);
  });

  it("offers Propose as shared definition for ad-hoc SQL charts and submits it", async () => {
    proposeMeasureCandidate.mockReset().mockResolvedValue({ id: "mc-1", status: "pending" });
    render(<AnswerCharts charts={[{ ...bars, sql: "SELECT currency, total FROM v WHERE x" }]} question="invoiced by currency" />);
    expect(screen.getByTestId("chart-propose")).toHaveTextContent("Suggest as a company figure");
    fireEvent.click(screen.getByTestId("chart-propose"));
    await waitFor(() => expect(proposeMeasureCandidate).toHaveBeenCalledWith({
      title: "Invoiced by currency",
      question: "invoiced by currency",
      sql: "SELECT currency, total FROM v WHERE x",
      source_kind: "manual",
    }));
    await waitFor(() => expect(screen.getByTestId("chart-proposed")).toHaveTextContent("Suggested"));
    expect(screen.queryByText(/Propose as shared definition/)).toBeNull();
    // anyone who cannot approve company figures is not offered to suggest one
    cleanup();
    ownerReader = false;
    render(<AnswerCharts charts={[{ ...bars, sql: "SELECT currency, total FROM v WHERE x" }]} question="invoiced by currency" />);
    expect(screen.queryByTestId("chart-propose")).toBeNull();
    ownerReader = true;
  });
});
