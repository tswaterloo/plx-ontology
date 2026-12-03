// Role-aware filtering and ranking for Assist workflow templates (pure, tested independently).
// Hides internal Mission Control workflow templates from non-admin/non-owner viewers and ranks
// starter templates so each department/role sees its most relevant operational workflows first.
import type { AssistWorkflowTemplate } from "./api";
import type { Me } from "./types";

export type TemplateViewer = Pick<Me, "owner" | "ops_reader" | "roles"> | null | undefined;

type TemplateRoleKey =
  | "operations"
  | "purchasing"
  | "quality"
  | "rnd"
  | "customer_service"
  | "finance"
  | "owner";

const ROLE_BUCKETS: Record<string, TemplateRoleKey> = {
  operations: "operations",
  warehouse: "operations",
  shipping: "operations",
  receiving: "operations",
  logistics: "operations",
  manufacturing: "operations",
  production: "operations",
  production_planning: "operations",
  planning: "operations",
  inventory: "operations",
  fulfillment: "operations",
  purchasing: "purchasing",
  procurement: "purchasing",
  buyer: "purchasing",
  supply_chain: "purchasing",
  quality: "quality",
  qa: "quality",
  qc: "quality",
  qa_qc: "quality",
  quality_control: "quality",
  quality_assurance: "quality",
  rnd: "rnd",
  r_d: "rnd",
  r_and_d: "rnd",
  research: "rnd",
  research_and_development: "rnd",
  development: "rnd",
  customer_service: "customer_service",
  customer_care: "customer_service",
  cs: "customer_service",
  sales: "customer_service",
  account_management: "customer_service",
  finance: "finance",
  receivables: "finance",
  payables: "finance",
  ar: "finance",
  ap: "finance",
  accounts_receivable: "finance",
  accounts_payable: "finance",
  accounting: "finance",
  billing: "finance",
  collections: "finance",
  owner: "owner",
  executive: "owner",
  leadership: "owner",
  management: "owner",
  admin: "owner",
};

const PRIORITY_BY_ROLE: Record<TemplateRoleKey | "default", readonly string[]> = {
  operations: [
    "customer-order-status-digest",
    "late-pos-weekly",
    "po-goes-late",
    "qc-hold-impact",
    "daily-morning-brief",
    "qa-coa-followup",
    "uninvoiced-shipments-check",
    "teams-from-sender",
    "mail-from-sender",
    "reconcile-supplier-invoices",
    "ap-ar-overdue-review",
  ],
  purchasing: [
    "late-pos-weekly",
    "po-goes-late",
    "reconcile-supplier-invoices",
    "daily-morning-brief",
    "customer-order-status-digest",
    "mail-from-sender",
    "qc-hold-impact",
    "qa-coa-followup",
    "uninvoiced-shipments-check",
    "teams-from-sender",
    "ap-ar-overdue-review",
  ],
  quality: [
    "qc-hold-impact",
    "qa-coa-followup",
    "daily-morning-brief",
    "customer-order-status-digest",
    "late-pos-weekly",
    "po-goes-late",
    "mail-from-sender",
    "teams-from-sender",
    "uninvoiced-shipments-check",
    "reconcile-supplier-invoices",
    "ap-ar-overdue-review",
  ],
  rnd: [
    "qa-coa-followup",
    "qc-hold-impact",
    "daily-morning-brief",
    "mail-from-sender",
    "teams-from-sender",
    "customer-order-status-digest",
    "late-pos-weekly",
    "po-goes-late",
    "uninvoiced-shipments-check",
    "reconcile-supplier-invoices",
    "ap-ar-overdue-review",
  ],
  customer_service: [
    "customer-order-status-digest",
    "mail-from-sender",
    "qc-hold-impact",
    "daily-morning-brief",
    "uninvoiced-shipments-check",
    "teams-from-sender",
    "late-pos-weekly",
    "po-goes-late",
    "qa-coa-followup",
    "reconcile-supplier-invoices",
    "ap-ar-overdue-review",
  ],
  finance: [
    "ap-ar-overdue-review",
    "uninvoiced-shipments-check",
    "reconcile-supplier-invoices",
    "daily-morning-brief",
    "customer-order-status-digest",
    "late-pos-weekly",
    "mail-from-sender",
    "po-goes-late",
    "teams-from-sender",
    "qc-hold-impact",
    "qa-coa-followup",
  ],
  owner: [
    "daily-morning-brief",
    "late-pos-weekly",
    "customer-order-status-digest",
    "ap-ar-overdue-review",
    "qc-hold-impact",
    "uninvoiced-shipments-check",
    "po-goes-late",
    "reconcile-supplier-invoices",
    "qa-coa-followup",
    "mail-from-sender",
    "teams-from-sender",
    "mc-question-prep",
  ],
  default: [
    "daily-morning-brief",
    "customer-order-status-digest",
    "late-pos-weekly",
    "po-goes-late",
    "qc-hold-impact",
    "mail-from-sender",
    "teams-from-sender",
    "qa-coa-followup",
    "uninvoiced-shipments-check",
    "reconcile-supplier-invoices",
    "ap-ar-overdue-review",
  ],
};

export function isWorkflowAdmin(me: TemplateViewer): boolean {
  return Boolean(me?.owner || me?.ops_reader);
}

export function isInternalMcTemplate(
  tpl: Pick<AssistWorkflowTemplate, "template_id" | "name" | "description" | "trigger">,
): boolean {
  if (tpl.template_id === "mc-question-prep") return true;
  const trigger = tpl.trigger && typeof tpl.trigger === "object" ? tpl.trigger : null;
  if (trigger && trigger.event === "mc_question") return true;
  return /\bmission\s+control\b/i.test(`${tpl.name ?? ""} ${tpl.description ?? ""}`);
}

function resolveViewerRoleBuckets(me: TemplateViewer): TemplateRoleKey[] {
  const out: TemplateRoleKey[] = [];
  const seen = new Set<TemplateRoleKey>();
  for (const raw of me?.roles ?? []) {
    for (const part of raw.split(/[,;/]+/)) {
      const key = part.trim().toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");
      if (!key) continue;
      const bucket = ROLE_BUCKETS[key];
      if (bucket && !seen.has(bucket)) {
        seen.add(bucket);
        out.push(bucket);
      }
    }
  }
  if (out.length === 0 && me?.owner) {
    out.push("owner");
  }
  return out;
}

/**
 * Filter internal Mission Control templates for non-admin users and rank templates by the viewer's
 * role/department so operational/warehouse staff never see AP/AR overdue review ranked #1.
 */
export function prepareWorkflowTemplates(
  templates: readonly AssistWorkflowTemplate[],
  me: TemplateViewer,
): AssistWorkflowTemplate[] {
  const admin = isWorkflowAdmin(me);
  const visible = admin ? [...templates] : templates.filter((t) => !isInternalMcTemplate(t));
  if (visible.length <= 1) return visible;

  const buckets = resolveViewerRoleBuckets(me);
  const lists = buckets.length > 0 ? buckets.map((b) => PRIORITY_BY_ROLE[b]) : [PRIORITY_BY_ROLE.default];

  const rankOf = (tpl: AssistWorkflowTemplate): number => {
    let best = Number.POSITIVE_INFINITY;
    for (const list of lists) {
      const idx = list.indexOf(tpl.template_id);
      if (idx >= 0 && idx < best) best = idx;
    }
    return best;
  };

  return visible
    .map((tpl, idx) => ({ tpl, rank: rankOf(tpl), idx }))
    .sort((a, b) => a.rank - b.rank || a.idx - b.idx)
    .map((entry) => entry.tpl);
}
