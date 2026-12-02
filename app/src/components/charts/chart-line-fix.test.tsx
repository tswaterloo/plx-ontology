import { readFileSync } from "node:fs";
import { join } from "node:path";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { smooth } from "@/app/(w)/parts";
import { ChartView, type AskChart } from "./chart-view";

describe("Graph line bug fixes (CSS keyframes, null gaps, single-point, combo, trendline)", () => {
  afterEach(() => {
    cleanup();
  });

  it("removes static stroke-dasharray: 1 traps, resets to none at 100% and in reduced motion, and drops legacy.css overrides", () => {
    const globalsCss = readFileSync(join(__dirname, "../../app/globals.css"), "utf8");
    const legacyCss = readFileSync(join(__dirname, "../../app/(w)/legacy.css"), "utf8");

    // Keyframe draws cleanly and releases stroke-dasharray to none at 100%
    expect(globalsCss).toMatch(/@keyframes plx-line-draw[\s\S]*?100%\s*\{\s*stroke-dasharray:\s*none;\s*stroke-dashoffset:\s*0;\s*\}/);
    // Neither .chart-line nor .chart-spark-line sets static stroke-dasharray: 1 outside keyframes
    expect(globalsCss).not.toMatch(/\.chart-line\s*\{[^}]*stroke-dasharray:\s*1\b/);
    expect(globalsCss).not.toMatch(/\.chart-spark-line\s*\{[^}]*stroke-dasharray:\s*1\b/);
    // Reduced-motion explicitly clears stroke-dasharray & stroke-dashoffset
    expect(globalsCss).toMatch(/@media\s*\(prefers-reduced-motion:\s*reduce\)[\s\S]*?\.chart-line,\s*\.chart-spark-line\s*\{[\s\S]*?stroke-dasharray:\s*none\s*!important;[\s\S]*?stroke-dashoffset:\s*0\s*!important;/);

    // legacy.css no longer overrides globals.css with stale chart-draw / stroke-dasharray: 1 rules
    expect(legacyCss).not.toContain("@keyframes chart-draw");
    expect(legacyCss).not.toMatch(/\[data-draw="in"\]\s*\.chart-line/);
  });

  it("splits line and area series cleanly across null and non-finite gaps without connecting missing points or producing NaN", () => {
    const gapped: AskChart = {
      kind: "line",
      title: "Weekly shipments with outage",
      x: "week",
      labels: ["W1", "W2", "W3", "W4", "W5", "W6"],
      series: [{ name: "shipments", values: [12, 18, null, Number.NaN, 24, 30] }],
    };

    const { container } = render(<ChartView chart={gapped} />);
    expect(container.innerHTML).not.toContain("NaN");
    expect(container.innerHTML).not.toContain("Infinity");

    const svg = screen.getByRole("img", { name: "Weekly shipments with outage" });
    const lines = Array.from(svg.querySelectorAll("polyline.chart-line"));
    const areas = Array.from(svg.querySelectorAll("path.chart-area"));
    expect(lines).toHaveLength(2);
    expect(areas).toHaveLength(2);

    // Segment 1 has 2 points (W1, W2); Segment 2 has 2 points (W5, W6)
    expect(lines[0].getAttribute("points")?.trim().split(/\s+/)).toHaveLength(2);
    expect(lines[1].getAttribute("points")?.trim().split(/\s+/)).toHaveLength(2);

    // All 4 valid points render visible circles
    const dots = Array.from(svg.querySelectorAll("circle.chart-value"));
    expect(dots).toHaveLength(4);
  });

  it("renders a crisp dot with no degenerate 1-point polyline for single-point and isolated-point line series", () => {
    const singlePt: AskChart = {
      kind: "line",
      title: "Single point series",
      x: "month",
      labels: ["Jan", "Feb", "Mar"],
      series: [{ name: "orders", values: [null, 45, null] }],
    };

    const { container } = render(<ChartView chart={singlePt} />);
    expect(container.innerHTML).not.toContain("NaN");
    const svg = screen.getByRole("img", { name: "Single point series" });
    expect(svg.querySelectorAll("polyline.chart-line")).toHaveLength(0);
    const dots = Array.from(svg.querySelectorAll("circle.chart-value"));
    expect(dots).toHaveLength(1);
    expect(dots[0].getAttribute("r")).toBe("4.5");
  });

  it("handles combo right-axis null gaps, horizontal-flag line safety, flat lines, and hover crosshairs", () => {
    const combo: AskChart = {
      kind: "combo",
      title: "Orders vs on-time rate",
      x: "month",
      labels: ["Jan", "Feb", "Mar", "Apr", "May"],
      series: [
        { name: "orders", values: [20, 30, 25, 40, 35] },
        { name: "on_time_pct", axis: "right", values: [90, 92, null, 88, 95] },
      ],
      spec: { kind: "combo", x: "month", y: ["orders", "on_time_pct"], horizontal: true },
    };

    const { container } = render(<ChartView chart={combo} />);
    expect(container.innerHTML).not.toContain("NaN");
    const svg = screen.getByRole("img", { name: "Orders vs on-time rate" });
    // Right-axis line breaks cleanly across March null into 2 polylines
    expect(svg.querySelectorAll("polyline.chart-line")).toHaveLength(2);
    // Hovering produces crosshair and right-axis highlight ring
    fireEvent.mouseMove(svg.querySelectorAll("[data-hover]")[1], { clientX: 120, clientY: 60 });
    expect(svg.querySelector("[data-hover-crosshair]")).toBeTruthy();
  });

  it("preserves dashed strokeDasharray on scatter trendlines without .chart-line dasharray clobbering", () => {
    const scatter: AskChart = {
      kind: "scatter",
      title: "Lead time vs cost",
      x: "days",
      labels: ["A", "B", "C"],
      xs: [2, 5, 9],
      series: [{ name: "cost", values: [100, 150, 220] }],
      trend: { slope: 17, intercept: 65, r: 0.99, n: 3 },
    };

    render(<ChartView chart={scatter} />);
    const svg = screen.getByRole("img", { name: "Lead time vs cost" });
    const trendLine = svg.querySelector('line[stroke-dasharray="5 4"]');
    expect(trendLine).toBeTruthy();
    expect(trendLine?.getAttribute("class")).not.toContain("chart-line");
  });

  it("never produces NaN in smooth() even when consecutive points share identical X coordinates", () => {
    const d = smooth([
      [10, 20],
      [10, 40],
      [30, 15],
    ]);
    expect(d).toMatch(/^M10\.0,20\.0/);
    expect(d).not.toContain("NaN");
    expect(d).not.toContain("Infinity");
  });
});
