// A purchase order's lifecycle as its records and its mail state it (`/api/po/lifecycle`,
// `/api/po/mine`): each step recorded in a system, found in the mail (the exact words, the
// original opens) or missing, and the record updates the mail supports.

import type { Source } from "./types";
import { dayOf, type CustodyEvent, type MarkKind, type Promise_ } from "./custody";
import { countedWords, formatDate } from "./format";

export type StepKey = "ordered" | "sent" | "acknowledged" | "eta" | "shipped" | "delivered" | "received" | "invoiced";
export type StepState = "recorded" | "found" | "missing";

export interface LifecycleCitation {
  kind: string;
  handle: string;
  label: string;
  date?: string | null;
  snippet?: string | null;
  system?: string | null;
  open_url: string;
  /** a receipt's or supplier invoice's stored values; amounts are decimal strings in their own currency */
  values?: CitationValues | null;
}

export interface CitationValues {
  number?: string | null;
  quantity?: string | null;
  amount?: string | null;
  currency?: string | null;
  amount_due?: string | null;
  due_currency?: string | null;
  paid?: boolean | null;
  due_date?: string | null;
  payment?: "paid" | "credit_applied" | "open" | "credit" | "unpaid" | null;
}

export interface LifecycleStep {
  step: StepKey | string;
  state: StepState;
  date?: string | null;
  detail: string;
  confidence?: string | null;
  citations: LifecycleCitation[];
}

export interface LifecycleUpdate {
  key: string;
  kind: "portal_po_update" | "bc_po_comment" | "flag";
  po_number: string;
  supplier: string;
  title: string;
  reason: string;
  confidence: string;
  citations: LifecycleCitation[];
  system?: string | null;
  operation?: string | null;
  change: Record<string, unknown>;
  flag?: string | null;
}

export interface LifecyclePo {
  po_number: string;
  supplier_po_number?: string | null;
  po_handle: string;
  open_url: string;
  supplier: string;
  status: string;
  order_date?: string | null;
  eta_date?: string | null;
  stage: string;
  mine: boolean;
  steps: LifecycleStep[];
  updates: LifecycleUpdate[];
}

export interface PoLifecycle {
  as_of: string;
  events_status: string;
  items: LifecyclePo[];
}

export type GroupKey = "past_eta" | "awaiting_ack" | "delivered_no_receipt" | "invoice_no_receipt";

export interface MyPos {
  as_of: string;
  events_status: string;
  scope: "mine" | "all";
  evaluated: number;
  counts: Record<GroupKey, number>;
  groups: Record<GroupKey, LifecyclePo[]>;
  updates: LifecycleUpdate[];
}

export const STEP_LABEL: Record<StepKey, string> = {
  ordered: "Ordered",
  sent: "Sent",
  acknowledged: "Acknowledged",
  eta: "Supplier date",
  shipped: "Shipped",
  delivered: "Delivered",
  received: "Received",
  invoiced: "Invoiced",
};

export const GROUP_LABEL: Record<GroupKey, string> = {
  past_eta: "Past the supplier's date",
  awaiting_ack: "Awaiting acknowledgement",
  delivered_no_receipt: "Delivered, no receipt",
  invoice_no_receipt: "Invoiced, no receipt",
};

export const GROUPS: GroupKey[] = ["past_eta", "awaiting_ack", "delivered_no_receipt", "invoice_no_receipt"];

/** The system a citation's handle belongs to, as the source drawer names it. */
export function systemOf(c: LifecycleCitation): Source["system"] {
  const h = c.handle;
  if (c.kind === "email" || c.kind === "attachment" || h.startsWith("graph-mail://")) return "Email";
  if (h.startsWith("bc://")) return "BC";
  if (h.startsWith("api://sage.")) return "Sage";
  if (h.startsWith("api://public.generated_purchase_order")) return "FileMaker";
  if (h.startsWith("api://")) return "Portal";
  return "File";
}

/** A citation as the evidence drawer opens it: the original, with the exact words marked. */
export function sourceOf(c: LifecycleCitation): Source {
  return { handle: c.handle, label: c.label, quote: c.snippet ?? null, system: systemOf(c), open_url: null };
}

const MARK: Record<string, MarkKind> = {
  sent: "message",
  acknowledged: "promise",
  eta: "promise",
  shipped: "shipped",
  delivered: "receipt",
  invoiced: "document",
};

/** The mail-read steps of these POs as custody-rail events (one per cited message, on the day it
 * was said) and the supplier's dates as promises (said on the day of the message, promising the
 * step's date). Recorded steps are already on the rail from the record page itself. */
export function custodyExtra(items: LifecyclePo[]): { events: CustodyEvent[]; promises: Promise_[] } {
  const events: CustodyEvent[] = [];
  const promises: Promise_[] = [];
  for (const po of items) {
    for (const [si, st] of po.steps.entries()) {
      if (st.state !== "found") continue;
      const mark = MARK[st.step];
      if (!mark) continue;
      const label = STEP_LABEL[st.step as StepKey] ?? st.step;
      // one step is one event (the shipment, the acknowledgement): its first dated mention, the
      // mail repeating it (replies, forwards, copies) never draws it again; a supplier date is
      // the one step said anew in each message, so each says its own
      const said = new Set<string>();
      const dated = [...st.citations.entries()].sort(([, a], [, b]) => (a.date ?? "").localeCompare(b.date ?? ""));
      for (const [i, c] of dated) {
        const saidOn = dayOf(c.date);
        // a step is placed on its own date (the one the lifecycle shows: shipped on 9 Jul 2025),
        // the mail that told of it said apart ("mentioned 9 Apr 2026"); a supplier date is
        // placed on the day its message said it
        const own = st.step === "eta" ? null : dayOf(st.date);
        const day = own ?? saidOn;
        if (day === null) continue;
        const key = st.step === "eta" ? `${day}|${(c.snippet ?? "").trim().toLowerCase()}` : "";
        if (said.has(key)) continue;
        said.add(key);
        events.push({
          // a step is one fact (one shipment: two partial shipments are two steps), its id its place
          id: `lc-${po.po_handle}-${si}-${st.step}-${i}`,
          day,
          at: own !== null ? st.date! : c.date!,
          track: "Email",
          mark,
          // the step's words once ("Shipped: carrier ...", never "Shipped: Shipped: carrier ...")
          title: st.detail.toLowerCase().startsWith(label.toLowerCase()) ? st.detail : `${label}: ${st.detail}`,
          detail: [c.snippet ? `“${c.snippet}”` : null, own !== null && saidOn !== null && saidOn !== own ? `mentioned ${formatDate(c.date!)}` : null].filter(Boolean).join(" · ") || null,
          source: sourceOf(c),
        });
      }
      if (st.step === "eta" && st.date) {
        const promised = dayOf(st.date);
        const last = st.citations[st.citations.length - 1];
        const said = dayOf(last?.date);
        if (promised !== null && said !== null) promises.push({ day: said, promised, source: last ? sourceOf(last) : null });
      }
    }
  }
  return { events, promises };
}

/** The PO number a record page names ("PO 100573", "PO#5550"), or null. */
export function poNumberOf(label: string | null | undefined): string | null {
  const m = /(?:\bPO\b\s*#?\s*)?([A-Z]{0,3}\d{3,}(?:-\d+)?)/i.exec(label ?? "");
  return m ? m[1] : null;
}

/** Format a PO heading without double-prefixing ("PO100610" -> "PO100610", "100610" -> "PO 100610"). */
export function formatPoRef(poNumber: string): string {
  const trimmed = poNumber.trim();
  if (!trimmed) return "PO";
  if (/^PO(?:\s|#|-|\d)/i.test(trimmed)) return trimmed.replace(/^po/i, "PO");
  return `PO ${trimmed}`;
}

const LIFECYCLE_SYSTEM_LABEL: Readonly<Record<string, string>> = {
  filemaker: "FileMaker",
  fm: "FileMaker",
  portal: "Portal",
  bc: "Business Central",
  business_central: "Business Central",
  sage: "Sage 300",
  mc: "Mission Control",
};

/** Humanize raw system lists in lifecycle step details ("Open in filemaker,portal" -> "Open in FileMaker, Portal"). */
export function formatLifecycleDetail(detail: string): string {
  if (!detail) return detail;
  detail = countedWords(detail);
  return detail.replace(
    /\b(Open|Closed|Received|Recorded|Entered|Posted|Issued)\s+in\s+([a-z][a-z0-9_]*(?:\s*,\s*[a-z][a-z0-9_]*)*)\b/gi,
    (_m, verb: string, rawSystems: string) => {
      const parts = rawSystems
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean)
        .map((s) => LIFECYCLE_SYSTEM_LABEL[s.toLowerCase()] ?? s);
      return `${verb} in ${parts.join(", ")}`;
    },
  );
}
