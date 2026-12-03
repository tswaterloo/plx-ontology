// The first-week guide's words per role and the onboarding checklist's steps (pure, so the
// help page and the checklist are tested without a page). The role ids are the roster's
// (operating/autopilot_roster.py); each `autopilots` id is an enabled entry of
// operating/autopilot_registry.json (copy.test-style check in onboarding.test.ts).
import { roleLabel } from "./autopilot";
import type { Me } from "./types";

export type GuideRole = "owner" | "customer_service" | "purchasing" | "receivables" | "rnd" | "quality" | "production_planning" | "finance";

const ROLE_ALIASES: Record<string, GuideRole> = {
  owner: "owner",
  executive: "owner",
  leadership: "owner",
  management: "owner",
  admin: "owner",
  customer_service: "customer_service",
  customer_care: "customer_service",
  cs: "customer_service",
  sales: "customer_service",
  account_management: "customer_service",
  purchasing: "purchasing",
  procurement: "purchasing",
  buyer: "purchasing",
  supply_chain: "purchasing",
  receivables: "receivables",
  ar: "receivables",
  accounts_receivable: "receivables",
  billing: "receivables",
  collections: "receivables",
  rnd: "rnd",
  r_d: "rnd",
  r_and_d: "rnd",
  research: "rnd",
  research_and_development: "rnd",
  development: "rnd",
  quality: "quality",
  qa: "quality",
  qc: "quality",
  qa_qc: "quality",
  quality_control: "quality",
  quality_assurance: "quality",
  production_planning: "production_planning",
  planning: "production_planning",
  production: "production_planning",
  operations: "production_planning",
  warehouse: "production_planning",
  shipping: "production_planning",
  receiving: "production_planning",
  logistics: "production_planning",
  manufacturing: "production_planning",
  inventory: "production_planning",
  finance: "finance",
  payables: "finance",
  ap: "finance",
  accounts_payable: "finance",
  accounting: "finance",
};

/** Resolve a signed-in reader's default /help role from their known work roles or owner grant. */
export function defaultRoleForViewer(me: Pick<Me, "owner" | "roles"> | null | undefined): GuideRole | null {
  if (!me) return null;
  for (const raw of me.roles ?? []) {
    const key = raw.trim().toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");
    if (!key) continue;
    if (key in ROLE_ALIASES) return ROLE_ALIASES[key];
    for (const part of raw.split(/[,;/]+/)) {
      const sub = part.trim().toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "");
      if (sub && sub in ROLE_ALIASES) return ROLE_ALIASES[sub];
    }
  }
  return me.owner ? "owner" : null;
}

export type RoleGuide = {
  role: GuideRole;
  /** What the Workbench does for this role, one plain sentence each. */
  does: string[];
  /** The record a person in this role looks up most, for the checklist hint. */
  lookUp: string;
  /** Questions typed the way a person in this role asks them. */
  asks: string[];
  /** Autopilot workflows that prepare this role's routine items (registry ids). */
  autopilots: string[];
  /** Pages worth opening in week one besides My work and Ask. */
  pages: { href: string; label: string }[];
};

export const GUIDES: RoleGuide[] = [
  {
    role: "owner",
    does: [
      "Puts what needs you first on Home: late purchase orders, orders losing money, quality holds and approvals.",
      "Answers questions across BC, the Portal, Sage, mail and Teams in one place, with the records behind each number.",
      "Shows on Team who is busy and what is waiting on whom, and on Insights how the company's work and customers move week to week.",
      "Reviews the week with you on Meetings: orders, shipments, invoices and what slipped, against the week before.",
    ],
    lookUp: "a customer, a supplier or an order you want the latest on",
    asks: ["What needs my attention today?", "Which customers owe us the most, and how overdue are they?", "How did this week's orders compare with last week's?"],
    autopilots: [],
    pages: [{ href: "/team", label: "Team" }, { href: "/insights", label: "Insights" }, { href: "/meetings?view=weekly", label: "Weekly review" }],
  },
  {
    role: "customer_service",
    does: [
      "Shows customer mail that is waiting on you, with the sales order it is about already found.",
      "Puts an order's history in one place: what the customer sent, what we confirmed, what shipped and when.",
      "Drafts the order entry from a customer PO in your inbox so you can check it against the PO side by side.",
      "Answers status questions with the dates from BC and the Portal, and says which one is newer when they differ.",
    ],
    lookUp: "a sales order or customer PO number you are working on",
    asks: ["Where is sales order 10432 and when does it ship?", "What did Acme last ask us about their June order?", "Which of my customer orders are at risk of shipping late?"],
    autopilots: ["customer_po", "customer_request", "reply_prep"],
    pages: [{ href: "/?show=alerts", label: "Alerts" }],
  },
  {
    role: "purchasing",
    does: [
      "Lists POs the supplier has not confirmed, and POs past their promised date, on Late POs.",
      "Reads supplier mail for new ship dates and puts the date next to the PO it changes.",
      "Shows a supplier's record with open POs, late history and the last mail from each contact.",
      "Drafts the follow-up to a supplier for you to edit and send yourself.",
    ],
    lookUp: "a PO number or a supplier you buy from",
    asks: ["Has the supplier confirmed PO 4512 and when does it ship?", "Which POs from Northfield are late this month?", "What did we last tell the supplier about the resin shortage?"],
    autopilots: ["po_followup", "supplier_eta", "reply_prep"],
    pages: [{ href: "/?show=late", label: "Late POs" }],
  },
  {
    role: "receivables",
    does: [
      "Shows shipments that have no invoice yet, with the order and the shipping papers behind each one.",
      "Matches a customer remittance to the invoices it pays and shows what is left unmatched.",
      "Puts a customer's open invoices, promises to pay and the last collections mail on one page.",
      "Drafts the reply to an invoice question for you to check and send yourself.",
    ],
    lookUp: "an invoice number or a customer with open invoices",
    asks: ["Which invoices does the remittance from Acme on Monday cover?", "What has Brightline promised to pay this month?", "Which shipments from last week have no invoice yet?"],
    autopilots: ["invoice_entry", "cash_application", "reply_prep"],
    pages: [{ href: "/?show=alerts", label: "Alerts" }],
  },
  {
    role: "rnd",
    does: [
      "Finds the mail, specs and test results behind a project, including files on SharePoint you can open.",
      "Shows which samples went out, to which customer, and what they said back.",
      "Reminds you of tasks assigned to you in Planner and Mission Control.",
    ],
    lookUp: "a sample project, a formula code or a customer you are developing for",
    asks: ["What is the status of the sample project for Acme's new coating?", "Which samples have we sent this month with no reply?", "Where is the latest spec sheet for formula 2207?"],
    autopilots: ["task_assigned", "reply_prep", "meeting_followup"],
    pages: [],
  },
  {
    role: "quality",
    does: [
      "Shows lots on QC hold or failed, with the test results and the orders that wait on them.",
      "Finds the CoA and certificates a customer asks for and shows which ones are missing.",
      "Puts a lot's tests, release and shipments in one timeline.",
      "Lists customer requests for documents that are waiting on you.",
    ],
    lookUp: "a lot number or a product you release",
    asks: ["Which lots are on hold and which orders are waiting on them?", "Do we have a CoA for lot 24-0815?", "What did the lab find on the last three batches of product 330?"],
    autopilots: ["qc_hold", "customer_request", "reply_prep"],
    pages: [{ href: "/?show=alerts", label: "Alerts" }],
  },
  {
    role: "production_planning",
    does: [
      "Shows which orders are short of material and which POs would cover them.",
      "Puts supplier ship dates next to the production dates that depend on them.",
      "Lists late POs for materials you plan with, by supplier.",
      "Drafts a short summary after a meeting you organized, with who agreed to do what, for you to send.",
    ],
    lookUp: "a sales order you are planning or a raw material",
    asks: ["Which orders next week are short of material?", "When does the resin on PO 4512 arrive and which orders need it?", "What changed in the production plan since Monday?"],
    autopilots: ["supplier_eta", "task_assigned", "meeting_followup"],
    pages: [
      { href: "/?show=late", label: "Late POs" },
      { href: "/meetings", label: "Meetings" },
    ],
  },
  {
    role: "finance",
    does: [
      "Shows approvals waiting on you, from Mission Control and from mail, with the record each one is about.",
      "Puts a supplier invoice next to the PO and receipt it bills, and points out when the quantities differ.",
      "Shows a customer's or supplier's open balance and the mail behind it.",
      "Keeps payroll, HR and personal finance files hidden unless your role covers them.",
    ],
    lookUp: "a supplier invoice or a customer with an open balance",
    asks: ["Which approvals are waiting on me?", "Does the Northfield invoice for PO 4512 match what we received?", "What is Acme's open balance and when did they last pay?"],
    autopilots: ["mail_approval_request", "cash_application"],
    pages: [{ href: "/?show=alerts", label: "Alerts" }],
  },
];

export const guideFor = (role: string): RoleGuide | null => GUIDES.find((g) => g.role === role) ?? null;
export const guideLabel = (role: GuideRole) => roleLabel(role);

/** How Assist automation opt-in works, the same for every role. The bar is the gate's precision in
 * operating/autopilot_write_rules.json (0.9). */
export const AUTOPILOT_STEPS: string[] = [
  "Assist automation is off for you when you start. Nobody else can turn it on for you, the owner included.",
  "Each workflow is switched on one at a time, by you, on the Assist page under Automations.",
  "A workflow can be turned on only after it matched what you did yourself on enough of your past items, at least 90% of them.",
  "Once on, it handles routine items only. Money, prices, credit, permissions and new customers or suppliers always come to you.",
  "If its score drops below 90%, it turns itself off and tells you why. You can turn it on again once it passes.",
  "Pause everything stops all of yours at once. Turn off stops one.",
];

export const FEEDBACK_STEPS: string[] = [
  "Press F, or choose Give feedback in the menu under your name.",
  "Say what you expected and what you saw. One line is enough.",
  "Every answer and record also has a thumbs up and down. Use them when an answer is wrong.",
  "You can see what happened to your notes on the Feedback list.",
];

export type Step = { id: string; label: string; hint: string; href?: string };

/** The week-one checklist for a role: the same six steps, with the role's own record and question. */
export function checklistFor(role: GuideRole | null): Step[] {
  const g = role ? guideFor(role) : null;
  return [
    { id: "sign_in", label: "Sign in", hint: "Done: you are signed in. Sign in the same way next time." },
    { id: "my_work", label: "Read today's Home", hint: "Open an item to see why it is listed.", href: "/" },
    { id: "look_up", label: "Look up a record", hint: `Type ${g ? g.lookUp : "an order, PO, lot or invoice number"} into Search.` },
    { id: "ask", label: "Ask one question", hint: g ? `For example: ${g.asks[0]}` : "Ask in your own words. The answer lists its sources.", href: "/ask" },
    { id: "autopilot", label: "Look at your switches", hint: "They decide what is prepared for you in Assist. Nothing goes out without your click.", href: "/assist?show=switches" },
    { id: "feedback", label: "Send one feedback note", hint: "Tell us one thing that was wrong, missing or slow." },
  ];
}

/** Where a reader's ticked steps are kept (this browser only). */
export const checklistKey = (principal: string) => `plx.onboarding.done.${principal}`;
/** Where a reader's chosen role on the help page is kept (this browser only). */
export const roleKey = (principal: string) => `plx.onboarding.role.${principal}`;

export function readDone(principal: string): string[] {
  try {
    const raw = window.localStorage.getItem(checklistKey(principal));
    const v: unknown = raw ? JSON.parse(raw) : [];
    return Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : [];
  } catch {
    return [];
  }
}

export function writeDone(principal: string, done: string[]): void {
  try {
    window.localStorage.setItem(checklistKey(principal), JSON.stringify(done));
  } catch {
    /* private mode: the ticks last until the page closes */
  }
}
