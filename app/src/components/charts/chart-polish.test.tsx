import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { applyChartKindOverride } from "@/components/ask-display-switcher";
import { ChartView, type AskChart } from "./chart-view";
import { waterfall } from "./scale";

describe("ChartView & scale polish guards (waterfall NaN/short series, horizontal override clear, zero-sum donut)", () => {
  afterEach(() => {
    cleanup();
  });

  it("coerces non-finite values to 0 in waterfall() so NaN/Infinity never poison running totals", () => {
    const steps = waterfall([100, Number.NaN, -30, Number.POSITIVE_INFINITY, null, undefined, 20]);
    expect(steps).toEqual([
      { from: 0, to: 100, total: false },
      { from: 100, to: 100, total: false },
      { from: 100, to: 70, total: false },
      { from: 70, to: 70, total: false },
      { from: 70, to: 70, total: false },
      { from: 70, to: 70, total: false },
      { from: 70, to: 90, total: false },
      { from: 0, to: 90, total: true },
    ]);
  });

  it("aligns short/empty waterfall series to labels.length and handles hover/click without throwing", () => {
    const onPointClick = vi.fn();
    const shortWaterfall: AskChart = {
      kind: "waterfall",
      title: "Variance bridge",
      x: "step",
      labels: ["Opening", "Add", "Remove", "Adjustment"],
      series: [{ name: "delta", values: [100, Number.NaN] }],
    };

    const { container, rerender } = render(<ChartView chart={shortWaterfall} onPointClick={onPointClick} />);
    expect(container.innerHTML).not.toContain("NaN");
    expect(container.innerHTML).not.toContain("Infinity");

    const svg = screen.getByRole("img", { name: "Variance bridge" });
    const bands = Array.from(svg.querySelectorAll("[data-hover]"));
    expect(bands.length).toBe(5); // 4 labels + Total
    for (const band of bands) {
      fireEvent.mouseMove(band, { clientX: 80, clientY: 60 });
      fireEvent.click(band);
    }
    expect(onPointClick).toHaveBeenCalledTimes(5);
    expect(onPointClick).toHaveBeenLastCalledWith(
      expect.objectContaining({ label: "Total", value: 100 }),
    );

    // Completely empty series array also renders and handles clicks without TypeError
    const emptySeries: AskChart = {
      kind: "waterfall",
      title: "Empty waterfall",
      x: "step",
      labels: ["A", "B"],
      series: [],
    };
    rerender(<ChartView chart={emptySeries} onPointClick={onPointClick} />);
    expect(container.innerHTML).not.toContain("NaN");
    const emptyBands = Array.from(screen.getByRole("img", { name: "Empty waterfall" }).querySelectorAll("[data-hover]"));
    for (const band of emptyBands) {
      fireEvent.mouseMove(band, { clientX: 80, clientY: 60 });
      fireEvent.click(band);
    }
  });

  it("clears horizontal spec when overriding a horizontal server chart to non-horizontal kinds and caps non-horizontal height", () => {
    const horizontalServerBar: AskChart = {
      kind: "bar",
      title: "Spend by supplier",
      x: "supplier",
      labels: Array.from({ length: 12 }, (_, i) => `Supplier ${i + 1}`),
      series: [{ name: "spend", values: Array.from({ length: 12 }, (_, i) => (i + 1) * 100) }],
      spec: { kind: "bar", x: "supplier", y: ["spend"], horizontal: true, stacked: false },
    };

    for (const target of ["line", "area", "waterfall", "pie", "donut", "scatter"] as const) {
      const overridden = applyChartKindOverride(horizontalServerBar, target);
      expect(overridden.kind).toBe(target);
      expect(overridden.spec?.horizontal).toBe(false);
    }

    // Even if a line chart arrives directly with stale spec.horizontal: true, ChartView does not inflate height
    const staleHorizontalLine: AskChart = {
      ...horizontalServerBar,
      kind: "line",
    };
    const normalLine: AskChart = {
      ...horizontalServerBar,
      kind: "line",
      spec: { ...horizontalServerBar.spec!, kind: "line", horizontal: false },
    };
    const { rerender } = render(<ChartView chart={staleHorizontalLine} />);
    const staleBox = screen.getByRole("img", { name: "Spend by supplier" }).getAttribute("viewBox");
    rerender(<ChartView chart={normalLine} />);
    const normalBox = screen.getByRole("img", { name: "Spend by supplier" }).getAttribute("viewBox");
    expect(staleBox).toBe(normalBox);
  });

  it("displays '0' instead of '1' in donut center when all slice values sum to <= 0", () => {
    const zeroDonut: AskChart = {
      kind: "donut",
      title: "Zero share breakdown",
      x: "category",
      labels: ["Alpha", "Beta"],
      series: [{ name: "share", values: [0, 0] }],
    };

    render(<ChartView chart={zeroDonut} />);
    const svg = screen.getByRole("img", { name: "Zero share breakdown" });
    const centerTexts = Array.from(svg.querySelectorAll("text.chart-value")).map((el) => el.textContent);
    expect(centerTexts[0]).toBe("0");
    expect(centerTexts[0]).not.toBe("1");
  });
});
