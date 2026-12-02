import { describe, expect, it } from "vitest";
import { orderAndFillMonths } from "./time-axis";

describe("orderAndFillMonths", () => {
  it("sorts and fills missing months with a gap, across a year end", () => {
    const r = orderAndFillMonths(["2026-02", "2025-11"], [{ name: "v", values: [2, 1] }]);
    expect(r.labels).toEqual(["2025-11", "2025-12", "2026-01", "2026-02"]);
    expect(r.series[0].values).toEqual([1, null, null, 2]);
    expect(r.added).toBe(2);
  });
  it("fills 0 when told the value is a sum", () => {
    expect(orderAndFillMonths(["2026-03", "2026-01"], [{ name: "v", values: [3, 1] }], 0).series[0].values).toEqual([1, 0, 3]);
  });
  it("leaves other labels and repeats alone", () => {
    expect(orderAndFillMonths(["b", "a"], [{ name: "v", values: [1, 2] }]).labels).toEqual(["b", "a"]);
    expect(orderAndFillMonths(["2026-01", "2026-01"], [{ name: "v", values: [1, 2] }]).added).toBe(0);
  });
});
