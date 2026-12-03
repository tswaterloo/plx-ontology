import { describe, expect, it } from "vitest";
import type { AssistWorkflowTemplate } from "./api";
import { isInternalMcTemplate, prepareWorkflowTemplates } from "./workflow-templates";

function tpl(template_id: string, name: string, trigger: Record<string, unknown> = {}): AssistWorkflowTemplate {
  return {
    template_id,
    name,
    description: `${name} description`,
    trigger_kind: Object.keys(trigger).length ? "event" : "schedule",
    trigger,
    trigger_summary: "Every Monday at 8:00 AM ET",
    instruction: name,
  };
}

const SAMPLE_TEMPLATES: AssistWorkflowTemplate[] = [
  tpl("ap-ar-overdue-review", "Weekly AP and AR overdue review"),
  tpl("uninvoiced-shipments-check", "Check shipped orders not yet invoiced"),
  tpl("reconcile-supplier-invoices", "Reconcile supplier invoices against POs"),
  tpl("daily-morning-brief", "Weekday morning open-work brief"),
  tpl("late-pos-weekly", "Weekly late POs by supplier"),
  tpl("po-goes-late", "Draft a supplier chase when a PO goes late", { event: "po_late" }),
  tpl("mc-question-prep", "Prepare an answer when a Mission Control question arrives", { event: "mc_question" }),
  tpl("qc-hold-impact", "Check order impact when a batch goes on QC hold", { event: "qc_hold" }),
  tpl("qa-coa-followup", "Follow up on missing QA Certificates of Analysis"),
  tpl("customer-order-status-digest", "Customer order status and backorder digest"),
];

describe("workflow template filtering and role ranking", () => {
  it("hides the internal Mission Control template from non-admin/non-owner users", () => {
    expect(isInternalMcTemplate(SAMPLE_TEMPLATES[6])).toBe(true);
    const warehouse = prepareWorkflowTemplates(SAMPLE_TEMPLATES, { owner: false, ops_reader: false, roles: ["Warehouse"] });
    expect(warehouse.map((t) => t.template_id)).not.toContain("mc-question-prep");
    expect(warehouse.some((t) => /mission control/i.test(t.name))).toBe(false);

    const owner = prepareWorkflowTemplates(SAMPLE_TEMPLATES, { owner: true, roles: [] });
    expect(owner.map((t) => t.template_id)).toContain("mc-question-prep");
  });

  it("ranks Operations/Warehouse templates ahead of AP/AR overdue review", () => {
    const ranked = prepareWorkflowTemplates(SAMPLE_TEMPLATES, { owner: false, roles: ["Warehouse"] });
    expect(ranked[0].template_id).toBe("customer-order-status-digest");
    expect(ranked[1].template_id).toBe("late-pos-weekly");
    expect(ranked[0].name).not.toContain("AP and AR");
    expect(ranked.at(-1)?.template_id).toBe("ap-ar-overdue-review");
  });

  it("ranks Finance/Receivables templates with AP/AR overdue review first", () => {
    const ranked = prepareWorkflowTemplates(SAMPLE_TEMPLATES, { owner: false, roles: ["Finance"] });
    expect(ranked[0].template_id).toBe("ap-ar-overdue-review");
    expect(ranked[1].template_id).toBe("uninvoiced-shipments-check");
  });

  it("ranks Purchasing and Quality templates for their roles", () => {
    const purchasing = prepareWorkflowTemplates(SAMPLE_TEMPLATES, { owner: false, roles: ["Purchasing"] });
    expect(purchasing[0].template_id).toBe("late-pos-weekly");
    expect(purchasing[1].template_id).toBe("po-goes-late");

    const quality = prepareWorkflowTemplates(SAMPLE_TEMPLATES, { owner: false, roles: ["Quality"] });
    expect(quality[0].template_id).toBe("qc-hold-impact");
    expect(quality[1].template_id).toBe("qa-coa-followup");
  });
});
