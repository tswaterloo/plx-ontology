import { describe, expect, it } from "vitest";
import { NEEDS_ORDER, presetFor, presetLayout } from "./home-modules";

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
