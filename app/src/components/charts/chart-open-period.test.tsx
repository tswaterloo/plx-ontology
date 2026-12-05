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

  it("line: the last month stands apart as a lighter hollow point marked so far, never joined to the trend", () => {
    const { container } = render(<ChartView chart={base("line", "Dec 2026")} />);
    // 12-05 owner walk: a line from November down to five days of December read as a crash
    expect(container.querySelectorAll("line.chart-partial")).toHaveLength(0);
    const solid = container.querySelector("polyline.chart-line");
    expect(solid?.getAttribute("points")?.split(" ").length).toBe(3);   // Sep, Oct, Nov only
    const apart = container.querySelectorAll("[data-partial-point]");
    expect(apart).toHaveLength(1);
    expect(apart[0].querySelector("circle")?.getAttribute("stroke-opacity")).toBe("0.55");
    expect(apart[0].textContent).toBe("so far");
    // the latest value said on the line is the last whole month's
    expect([...container.querySelectorAll("text.chart-value")].map((t) => t.textContent)).toContain("316");
    expect(container.textContent).not.toContain("8 so far");
  });

  it("bar: the open month is a lighter bar, the finished ones are not", () => {
    const { container } = render(<ChartView chart={base("bar", "Dec 2026")} />);
    const bars = [...container.querySelectorAll("rect.chart-bar")];
    expect(bars.length).toBe(4);
    expect(bars.filter((b) => b.getAttribute("stroke-dasharray"))).toHaveLength(0);
    expect(bars[3].getAttribute("fill-opacity")).toBe("0.4");
    expect(bars[0].getAttribute("fill-opacity")).toBe("1");
    const values = [...container.querySelectorAll("text.chart-value")].map((t) => t.textContent);
    expect(values).toContain("8 so far");
    expect(values).toContain("316");
  });

  it("with no open period said by the server nothing is set apart (never guessed from the label)", () => {
    const { container } = render(<ChartView chart={base("line", null)} />);
    expect(container.querySelectorAll("[data-partial-point]").length).toBe(0);
    expect(container.querySelector("polyline.chart-line")?.getAttribute("points")?.split(" ").length).toBe(4);
  });
});
