import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { ChartView, type AskChart } from "./chart-view";

const months = ["Sep 2026", "Oct 2026", "Nov 2026", "Dec 2026"];
const base = (kind: AskChart["kind"], open: string | null): AskChart => ({
  kind, title: "Orders booked", x: "month", labels: months,
  series: [{ name: "orders", values: [300, 310, 316, 8] }],
  ...(open ? { open_period: open } : {}),
} as AskChart);

describe("a month still in progress is not drawn as a fall", () => {
  afterEach(cleanup);

  it("line: the last month joins by a dashed edge and a hollow point, and is labelled so far", () => {
    const { container } = render(<ChartView chart={base("line", "Dec 2026")} />);
    expect(container.querySelectorAll("line.chart-partial").length).toBe(1);
    const solid = container.querySelector("polyline.chart-line");
    expect(solid?.getAttribute("points")?.split(" ").length).toBe(3);   // Sep, Oct, Nov only
    const hollow = [...container.querySelectorAll("circle.chart-value")].filter((c) => c.getAttribute("stroke-width") === "1.8");
    expect(hollow.length).toBe(1);
    expect(container.textContent).toContain("8 so far");
  });

  it("bar: the open month is faded and dashed, the finished ones are not", () => {
    const { container } = render(<ChartView chart={base("bar", "Dec 2026")} />);
    const bars = [...container.querySelectorAll("rect.chart-bar")];
    expect(bars.length).toBe(4);
    expect(bars.filter((b) => b.getAttribute("stroke-dasharray"))).toHaveLength(1);
    expect(bars[3].getAttribute("fill-opacity")).toBe("0.4");
    expect(bars[0].getAttribute("fill-opacity")).toBe("1");
  });

  it("with no open period said by the server nothing is dashed (never guessed from the label)", () => {
    const { container } = render(<ChartView chart={base("line", null)} />);
    expect(container.querySelectorAll("line.chart-partial").length).toBe(0);
    expect(container.querySelector("polyline.chart-line")?.getAttribute("points")?.split(" ").length).toBe(4);
  });
});
