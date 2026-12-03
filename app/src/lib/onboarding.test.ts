import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { AUTOPILOT_STEPS, FEEDBACK_STEPS, GUIDES, checklistFor, defaultRoleForViewer, guideFor, guideLabel } from "./onboarding";

const registry = JSON.parse(readFileSync(join(__dirname, "../../../operating/autopilot_registry.json"), "utf8")) as {
  autopilots: { id: string; label: string; enabled?: boolean }[];
};
const rules = JSON.parse(readFileSync(join(__dirname, "../../../operating/autopilot_write_rules.json"), "utf8")) as {
  gate: { precision: string };
};

describe("the first-week guides", () => {
  it("cover the seven staff roles with the roster's ids and labels", () => {
    expect(GUIDES.map((g) => g.role).sort()).toEqual(["customer_service", "finance", "owner", "production_planning", "purchasing", "quality", "receivables", "rnd"]);
    expect(GUIDES.map((g) => guideLabel(g.role))).toContain("R&D");
    expect(guideFor("payables")).toBeNull();
  });

  it("name only autopilot workflows the registry has switched on", () => {
    const enabled = new Set(registry.autopilots.filter((a) => a.enabled !== false).map((a) => a.id));
    const named = GUIDES.flatMap((g) => g.autopilots);
    expect(named.filter((id) => !enabled.has(id))).toEqual([]);
  });

  it("state the same accuracy bar as the autopilot gate", () => {
    const bar = `${Math.round(Number(rules.gate.precision) * 100)}%`;
    expect(AUTOPILOT_STEPS.filter((s) => s.includes(bar))).toHaveLength(2);
    expect(AUTOPILOT_STEPS.join(" ")).toMatch(/turns itself off/);
    expect(AUTOPILOT_STEPS[0]).toMatch(/off for you when you start/);
  });

  it("give each role its own record and question in the checklist", () => {
    const steps = checklistFor("purchasing");
    expect(steps.map((s) => s.id)).toEqual(["sign_in", "my_work", "look_up", "ask", "autopilot", "feedback"]);
    expect(steps.find((s) => s.id === "look_up")?.hint).toMatch(/PO number/);
    expect(steps.find((s) => s.id === "ask")?.hint).toBe(`For example: ${guideFor("purchasing")?.asks[0]}`);
    expect(steps.find((s) => s.id === "autopilot")?.hint).toContain("in Assist");
    expect(steps.find((s) => s.id === "autopilot")?.hint).not.toContain("on Home");
    expect(checklistFor(null).find((s) => s.id === "look_up")?.hint).toMatch(/order, PO, lot or invoice/);
  });

  it("use Assist terminology with zero stale Autopilot strings across all 8 roles", () => {
    for (const step of [...AUTOPILOT_STEPS, ...FEEDBACK_STEPS]) {
      expect(step).not.toMatch(/autopilot/i);
    }
    for (const g of GUIDES) {
      for (const line of [...g.does, g.lookUp, ...g.asks, ...g.pages.map((p) => p.label)]) {
        expect(line).not.toMatch(/autopilot/i);
      }
      for (const s of checklistFor(g.role)) {
        expect(s.label).not.toMatch(/autopilot/i);
        expect(s.hint).not.toMatch(/autopilot/i);
      }
    }
  });

  it("resolves a viewer's default /help role from work roles or owner grant", () => {
    expect(defaultRoleForViewer({ owner: false, roles: ["purchasing"] })).toBe("purchasing");
    expect(defaultRoleForViewer({ owner: false, roles: ["Warehouse"] })).toBe("production_planning");
    expect(defaultRoleForViewer({ owner: false, roles: ["QA/QC"] })).toBe("quality");
    expect(defaultRoleForViewer({ owner: false, roles: ["R&D"] })).toBe("rnd");
    expect(defaultRoleForViewer({ owner: false, roles: ["Receivables"] })).toBe("receivables");
    expect(defaultRoleForViewer({ owner: false, roles: ["Sales"] })).toBe("customer_service");
    expect(defaultRoleForViewer({ owner: true, roles: [] })).toBe("owner");
    expect(defaultRoleForViewer({ owner: false, roles: [] })).toBeNull();
  });
});
