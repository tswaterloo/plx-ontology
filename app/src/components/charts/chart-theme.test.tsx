import { readFileSync } from "node:fs";
import { join } from "node:path";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { ChartView, PIE_PALETTE, type AskChart } from "./chart-view";
import { INK, PALETTE, THRESHOLD } from "./scale";

const marks = (svg: Element, tag: string) =>
  Array.from(svg.querySelectorAll(tag)).filter((n) => !n.hasAttribute("data-hover"));

describe("chart palette and SVG styling", () => {
  it("exposes the zero-purple Genie-calibrated palette and Pure Matte Graphite ink tokens", () => {
    expect(PALETTE.dark).toEqual([
      "#5c9ce6", "#5da56f", "#dca138", "#d95b48",
      "#4ca6a8", "#d98245", "#7ea6d6", "#8fb35a",
    ]);
    expect(PALETTE.light).toEqual([
      "#2b6cb0", "#2f855a", "#b7791f", "#c53030",
      "#2c7a7b", "#c05621", "#3182ce", "#689f38",
    ]);
    const bannedPurple = ["#4f46e5", "#8994fa", "#a5b4fc", "#c084fc", "#7c3aed", "#a78bfa", "#6d28d9"];
    for (const hex of [...PALETTE.dark, ...PALETTE.light]) {
      expect(bannedPurple).not.toContain(hex.toLowerCase());
    }
    expect(INK.dark).toEqual({
      text: "#f3f3f3", muted: "#c8c8c8", grid: "#2a2a2a", axis: "#3d3d3d", ground: "#1e1e1e",
    });
    expect(INK.light).toEqual({
      text: "#111318", muted: "#3f4652", grid: "#e4e7ec", axis: "#cfd5de", ground: "#ffffff",
    });
  });

  it("renders subtle vertical gradient fills and crisp 2.5px strokes under line series", () => {
    const chart: AskChart = {
      kind: "line",
      title: "Monthly revenue",
      x: "month",
      labels: ["Jan", "Feb", "Mar"],
      series: [{ name: "revenue", values: [100, 140, 180] }],
    };
    render(<ChartView chart={chart} />);
    const svg = screen.getByRole("img", { name: "Monthly revenue" });
    const grad = svg.querySelector("defs linearGradient");
    expect(grad).toBeTruthy();
    const stops = Array.from(grad?.querySelectorAll("stop") ?? []);
    expect(stops).toHaveLength(2);
    expect(stops[0].getAttribute("stop-opacity")).toBe("0.2");
    expect(stops[1].getAttribute("stop-opacity")).toBe("0");
    const areaPath = svg.querySelector("path");
    expect(areaPath?.getAttribute("fill")).toBe(`url(#${grad?.getAttribute("id")})`);
    const line = svg.querySelector("polyline");
    expect(line?.getAttribute("stroke-width")).toBe("2.5");
  });

  it("renders rounded bar corners (rx=4), dashed horizontal gridlines, and inside value labels on wide horizontal bars", () => {
    const vertical: AskChart = {
      kind: "bar",
      title: "Orders by site",
      x: "site",
      labels: ["CAN", "USA"],
      series: [{ name: "orders", values: [42, 65] }],
    };
    render(<ChartView chart={vertical} />);
    const vSvg = screen.getByRole("img", { name: "Orders by site" });
    const vBars = marks(vSvg, "rect");
    expect(vBars).toHaveLength(2);
    for (const bar of vBars) {
      expect(bar.getAttribute("rx")).toBe("4");
      expect(bar.getAttribute("class")).toContain("transition-opacity");
    }
    const dashed = Array.from(vSvg.querySelectorAll('line[stroke-dasharray="3 3"]'));
    expect(dashed.length).toBeGreaterThanOrEqual(2);
    for (const grid of dashed) {
      expect(grid.getAttribute("opacity")).toBe("0.7");
      expect(grid.getAttribute("y1")).toBe(grid.getAttribute("y2"));
    }

    const horizontal: AskChart = {
      kind: "bar",
      title: "Orders horizontal",
      x: "site",
      labels: ["CAN", "USA"],
      series: [{ name: "orders", values: [42, 65] }],
      spec: { kind: "bar", x: "site", y: ["orders"], horizontal: true },
    };
    render(<ChartView chart={horizontal} />);
    const hSvg = screen.getByRole("img", { name: "Orders horizontal" });
    const hBars = marks(hSvg, "rect");
    expect(hBars).toHaveLength(2);
    for (const bar of hBars) {
      expect(bar.getAttribute("rx")).toBe("4");
      expect(bar.getAttribute("ry")).toBe("4");
    }
    expect(hSvg.querySelectorAll("line[stroke-dasharray]")).toHaveLength(0);
    // Wide horizontal bars display crisp value labels inside the bar
    expect(hSvg.textContent).toContain("42");
    expect(hSvg.textContent).toContain("65");
  });

  it("renders semantic threshold coloring and dashed reference badge for percentage score bars", () => {
    const chart: AskChart = {
      kind: "bar",
      title: "On-time rate by supplier",
      x: "supplier",
      labels: ["Acme", "Beacon", "Crest"],
      series: [{ name: "on_time_pct", values: [92, 74, 48] }],
      spec: { kind: "bar", x: "supplier", y: ["on_time_pct"], horizontal: true },
    };
    render(<ChartView chart={chart} />);
    const svg = screen.getByRole("img", { name: "On-time rate by supplier" });
    const refGroup = svg.querySelector("[data-reference-line]");
    expect(refGroup).toBeTruthy();
    expect(refGroup?.textContent).toContain("80%");
    const bars = Array.from(svg.querySelectorAll("rect.chart-bar-h"));
    expect(bars.map((b) => b.getAttribute("fill"))).toEqual([
      THRESHOLD.light.ok,
      THRESHOLD.light.risk,
      THRESHOLD.light.late,
    ]);
  });

  it("renders rich scatter dots (r=6.5) with quadrant mean crosshairs and diverging heatmap vertical scale", () => {
    const scatter: AskChart = {
      kind: "scatter",
      title: "Lead time vs volume",
      x: "volume",
      labels: ["A", "B", "C"],
      xs: [10, 20, 30],
      series: [{ name: "days", values: [4, 8, 12] }],
    };
    render(<ChartView chart={scatter} />);
    const sSvg = screen.getByRole("img", { name: "Lead time vs volume" });
    const dots = Array.from(sSvg.querySelectorAll("circle"));
    expect(dots).toHaveLength(3);
    expect(dots[0].getAttribute("r")).toBe("6.5");
    expect(dots[0].getAttribute("fill-opacity")).toBe("0.68");
    const crosshairs = sSvg.querySelector("[data-quadrant-crosshair]");
    expect(crosshairs).toBeTruthy();
    expect(crosshairs?.textContent).toContain("Avg X: 20");
    expect(crosshairs?.textContent).toContain("Avg Y: 8");

    const heatmap: AskChart = {
      kind: "heatmap",
      title: "Defects by shift",
      x: "week",
      labels: ["W1", "W2"],
      series: [{ name: "Day", values: [2, 10] }, { name: "Night", values: [6, 14] }],
    };
    render(<ChartView chart={heatmap} />);
    const hSvg = screen.getByRole("img", { name: "Defects by shift" });
    const scale = hSvg.querySelector("[data-heatmap-scale]");
    expect(scale).toBeTruthy();
    expect(scale?.textContent).toContain("14");
    expect(scale?.textContent).toContain("2");
  });

  it("shows the elevated frosted tooltip card on hover", () => {
    const chart: AskChart = {
      kind: "bar",
      title: "Tooltip check",
      x: "site",
      labels: ["CAN", "USA"],
      series: [{ name: "orders", values: [12, 34] }],
    };
    render(<ChartView chart={chart} />);
    const svg = screen.getByRole("img", { name: "Tooltip check" });
    fireEvent.mouseMove(svg.querySelectorAll("[data-hover]")[0]);
    const tip = screen.getByRole("tooltip");
    expect(tip.className).toContain("bg-raised");
    expect(tip.className).toContain("border-border-strong");
    expect(tip.className).toContain("shadow-lg");
    expect(tip.className).toContain("rounded-lg");
    expect(tip.className).toContain("px-3");
    expect(tip.className).toContain("py-2");
    expect(tip.className).toContain("tabular-nums");
  });

  it("draws a vertical hover crosshair on line charts and clamps tooltips inside narrow mobile boxes", () => {
    const rectSpy = vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
      width: 340,
      height: 240,
      x: 0,
      y: 0,
      top: 0,
      left: 0,
      right: 340,
      bottom: 240,
      toJSON: () => ({}),
    });
    try {
      const chart: AskChart = {
        kind: "line",
        title: "Daily trend",
        x: "day",
        labels: ["2026-11-01", "2026-11-02", "2026-11-03"],
        series: [{ name: "on_time_pct", values: [88, 91, 94] }],
      };
      render(<ChartView chart={chart} />);
      const svg = screen.getByRole("img", { name: "Daily trend" });
      fireEvent.mouseMove(svg.querySelectorAll("[data-hover]")[2], { clientX: 332, clientY: 232 });
      expect(svg.querySelector("[data-hover-crosshair]")).toBeTruthy();
      const tip = screen.getByRole("tooltip");
      expect(tip.textContent).toContain("94%");
      const leftPx = Number.parseFloat(tip.style.left);
      const topPx = Number.parseFloat(tip.style.top);
      expect(leftPx).toBeGreaterThanOrEqual(8);
      expect(topPx).toBeGreaterThanOrEqual(4);
    } finally {
      rectSpy.mockRestore();
    }
  });

  it("handles empty, single-point, and zero-variance data with zero NaN/Infinity SVG coordinates across chart kinds", () => {
    const cases: AskChart[] = [
      { kind: "bar", title: "Zero bar", x: "site", labels: ["A"], series: [{ name: "v", values: [0] }] },
      { kind: "line", title: "Flat line", x: "month", labels: ["Jan", "Feb"], series: [{ name: "v", values: [42, 42] }] },
      { kind: "scatter", title: "Single scatter", x: "x", labels: ["P1"], xs: [10], series: [{ name: "y", values: [10] }] },
      { kind: "scatter", title: "Empty scatter", x: "x", labels: ["P1"], xs: [null], series: [{ name: "y", values: [null] }] },
      { kind: "heatmap", title: "Flat heat", x: "w", labels: ["W1"], series: [{ name: "Ops", values: [5] }] },
      { kind: "funnel", title: "Empty funnel", x: "stage", labels: ["Lead"], series: [{ name: "n", values: [0] }] },
      { kind: "donut", title: "Single donut", x: "cat", labels: ["Only"], series: [{ name: "v", values: [100] }] },
      { kind: "kpi", title: "Single KPI", x: "m", labels: ["Nov"], series: [{ name: "v", values: [100] }] },
    ];
    for (const c of cases) {
      const { container, unmount } = render(<ChartView chart={c} />);
      expect(container.innerHTML).not.toContain("NaN");
      expect(container.innerHTML).not.toContain("Infinity");
      unmount();
    }
  });

  it("supports click-to-drill on bars, pie slices, and scatter dots via onPointClick", () => {
    const onPointClick = vi.fn();
    const chart: AskChart = {
      kind: "bar",
      title: "Spend by supplier",
      x: "supplier",
      labels: ["Acme", "Beacon"],
      series: [{ name: "spend", values: [1200, 800] }],
      currency: "CAD",
    };
    render(<ChartView chart={chart} onPointClick={onPointClick} />);
    const svg = screen.getByRole("img", { name: "Spend by supplier" });
    fireEvent.click(svg.querySelectorAll("[data-hover]")[0]);
    expect(onPointClick).toHaveBeenCalledWith(
      expect.objectContaining({ label: "Acme", value: 1200, formatted: "1,200 CAD" }),
    );
  });

  it("applies staggered GPU-composited entrance delays, active hover lift/dimming, gliding tooltip/crosshair, and reduced-motion guards across chart kinds", () => {
    // Bar staggered entrance + hover active lift & sibling dim + GPU-composited tooltip transform
    const barChart: AskChart = {
      kind: "bar",
      title: "Anim Bar",
      x: "site",
      labels: ["CAN", "USA", "EUR"],
      series: [{ name: "orders", values: [40, 80, 55] }],
    };
    const { unmount: u1 } = render(<ChartView chart={barChart} />);
    const barSvg = screen.getByRole("img", { name: "Anim Bar" });
    const bars = Array.from(barSvg.querySelectorAll("rect.chart-bar"));
    expect(bars).toHaveLength(3);
    expect((bars[0] as HTMLElement).style.getPropertyValue("--chart-delay")).toBe("0ms");
    expect((bars[1] as HTMLElement).style.getPropertyValue("--chart-delay")).toBe("20ms");
    expect((bars[2] as HTMLElement).style.getPropertyValue("--chart-delay")).toBe("40ms");

    fireEvent.mouseMove(barSvg.querySelectorAll("[data-hover]")[1], { clientX: 120, clientY: 80 });
    expect(bars[1].getAttribute("data-active")).toBe("true");
    expect(bars[0].getAttribute("fill-opacity")).toBe("0.42");
    const tip = screen.getByRole("tooltip");
    expect(tip.className).toContain("chart-tooltip");
    expect(tip.style.transform).toContain("translate3d(");
    u1();

    // Line chart: area fade + line draw + gliding crosshair + focus ring on hover
    const lineChart: AskChart = {
      kind: "line",
      title: "Anim Line",
      x: "month",
      labels: ["Jan", "Feb", "Mar"],
      series: [{ name: "revenue", values: [10, 25, 40] }],
    };
    const { unmount: u2 } = render(<ChartView chart={lineChart} />);
    const lineSvg = screen.getByRole("img", { name: "Anim Line" });
    expect(lineSvg.querySelector("path.chart-area")).toBeTruthy();
    expect(lineSvg.querySelector("polyline.chart-line")).toBeTruthy();
    fireEvent.mouseMove(lineSvg.querySelectorAll("[data-hover]")[1], { clientX: 90, clientY: 60 });
    const crosshair = lineSvg.querySelector("[data-hover-crosshair]") as HTMLElement | null;
    expect(crosshair?.getAttribute("class")).toContain("chart-crosshair");
    expect(crosshair?.style.transform).toContain("translateX(");
    expect(lineSvg.querySelector("circle.chart-hover-ring")).toBeTruthy();
    u2();

    // Donut radial slice entrance + hover slice expansion around center
    const donutChart: AskChart = {
      kind: "donut",
      title: "Anim Donut",
      x: "cat",
      labels: ["Alpha", "Beta"],
      series: [{ name: "share", values: [60, 40] }],
    };
    const { unmount: u3 } = render(<ChartView chart={donutChart} />);
    const donutSvg = screen.getByRole("img", { name: "Anim Donut" });
    const slices = Array.from(donutSvg.querySelectorAll("path.chart-slice"));
    expect(slices).toHaveLength(2);
    expect((slices[0] as HTMLElement).style.getPropertyValue("--slice-ox")).toMatch(/px$/);
    fireEvent.mouseMove(slices[0], { clientX: 80, clientY: 80 });
    expect(slices[0].getAttribute("data-active")).toBe("true");
    u3();

    // Funnel + Scatter hover ring + Heatmap cells + KPI entrance
    const scatterChart: AskChart = {
      kind: "scatter",
      title: "Anim Scatter",
      x: "x",
      labels: ["P1", "P2"],
      xs: [5, 15],
      series: [{ name: "y", values: [10, 20] }],
    };
    const { unmount: u4 } = render(<ChartView chart={scatterChart} />);
    const scatterSvg = screen.getByRole("img", { name: "Anim Scatter" });
    const dots = Array.from(scatterSvg.querySelectorAll("circle.chart-dot"));
    expect(dots).toHaveLength(2);
    fireEvent.mouseMove(dots[0], { clientX: 50, clientY: 50 });
    expect(dots[0].getAttribute("data-active")).toBe("true");
    expect(scatterSvg.querySelector("circle.chart-hover-ring")).toBeTruthy();
    u4();

    // Verify globals.css disables chart animations under prefers-reduced-motion
    const css = readFileSync(join(__dirname, "../../app/globals.css"), "utf8");
    expect(css).toContain("@media (prefers-reduced-motion: reduce)");
    expect(css).toContain(".chart-bar");
    expect(css).toContain(".chart-slice");
    expect(css).toContain(".chart-tooltip");
    expect(css).toContain(".chart-view-swap");
  });

  it("bounds the height of a 25-row ranking (sideways bars, no slanted names) and breaks ResizeObserver flip-flop loops", () => {
    let roCallback: ResizeObserverCallback | null = null;
    let currentWidth = 520;
    const origRO = globalThis.ResizeObserver;
    const origRaf = window.requestAnimationFrame;
    const origCancelRaf = window.cancelAnimationFrame;

    class MockRO {
      constructor(cb: ResizeObserverCallback) {
        roCallback = cb;
      }
      observe() {}
      unobserve() {}
      disconnect() {}
    }

    vi.stubGlobal("ResizeObserver", MockRO);
    window.requestAnimationFrame = ((cb: FrameRequestCallback) => {
      cb(16);
      return 1;
    }) as typeof window.requestAnimationFrame;
    window.cancelAnimationFrame = vi.fn();

    const getRectSpy = vi
      .spyOn(HTMLElement.prototype, "getBoundingClientRect")
      .mockImplementation(() => ({
        width: currentWidth,
        height: 320,
        top: 0,
        left: 0,
        right: currentWidth,
        bottom: 320,
        x: 0,
        y: 0,
        toJSON: () => ({}),
      }));

    try {
      const customers25: AskChart = {
        kind: "bar",
        title: "Customers waiting",
        x: "customer",
        labels: Array.from({ length: 25 }, (_, i) => `North American Distribution Partner #${i + 1} (Ontario)`),
        series: [{ name: "waiting_orders", values: Array.from({ length: 25 }, (_, i) => 25 - i) }],
      };

      render(<ChartView chart={customers25} />);
      const svg = screen.getByRole("img", { name: "Customers waiting" });
      const vbParts = (svg.getAttribute("viewBox") ?? "").split(" ").map(Number);
      const initialW = vbParts[2];
      const initialH = vbParts[3];

      // 25 customers are a ranking: one row each, never slanted, the height bounded
      expect(svg.querySelectorAll("text[transform]")).toHaveLength(0);
      expect(initialH).toBeLessThanOrEqual(520);
      expect(initialW).toBe(520);

      // Sub-2px jitter must be ignored without re-measuring/looping
      act(() => {
        currentWidth = 521;
        roCallback?.([], {} as ResizeObserver);
      });
      expect(Number((svg.getAttribute("viewBox") ?? "").split(" ")[2])).toBe(520);

      // Rapid scrollbar flip-flop oscillation (520 <-> 504) stabilizes on narrower width (504)
      act(() => {
        currentWidth = 504;
        roCallback?.([], {} as ResizeObserver);
        currentWidth = 520;
        roCallback?.([], {} as ResizeObserver);
        currentWidth = 504;
        roCallback?.([], {} as ResizeObserver);
        currentWidth = 520;
        roCallback?.([], {} as ResizeObserver);
      });
      expect(Number((svg.getAttribute("viewBox") ?? "").split(" ")[2])).toBe(504);
    } finally {
      getRectSpy.mockRestore();
      vi.stubGlobal("ResizeObserver", origRO);
      window.requestAnimationFrame = origRaf;
      window.cancelAnimationFrame = origCancelRaf;
    }
  });

  it("gives 12-month pie charts 12 distinct editorial colors without repeating shades", () => {
    expect(PIE_PALETTE.light).toHaveLength(12);
    expect(new Set(PIE_PALETTE.light).size).toBe(12);
    expect(new Set(PIE_PALETTE.dark).size).toBe(12);

    const pie12: AskChart = {
      kind: "pie",
      title: "Revenue by month",
      x: "month",
      labels: ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"],
      series: [{ name: "revenue", values: [10, 12, 11, 14, 15, 13, 16, 18, 17, 19, 20, 22] }],
    };
    render(<ChartView chart={pie12} />);
    const svg = screen.getByRole("img", { name: "Revenue by month" });
    const sliceFills = Array.from(svg.querySelectorAll("path.chart-slice")).map((el) => el.getAttribute("fill"));
    expect(sliceFills).toHaveLength(12);
    expect(new Set(sliceFills).size).toBe(12);
  });
});
