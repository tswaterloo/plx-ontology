"use client";

// Your job, as Assist covers it: the kinds of work your roles bring in, how much of each Assist
// does now (watching, preparing for your confirm, doing it by itself), how often it comes up, how
// often Assist got it right when checked, and what is open. The numbers are the server's own
// (/api/autopilot: role workflows, their checked accuracy and outcomes); nothing is estimated here.

import { getAutopilot } from "@/lib/api";
import type { AutopilotArea } from "@/lib/types";
import { plainError } from "@/lib/errors";
import { useLoad } from "@/app/(main)/live";
import { ago } from "./work";

const WORK: Record<string, string> = {
  ap_invoice_entry: "Entering supplier invoices",
  ap_supplier_invoice: "Supplier invoices and questions",
  ar_collections: "Collecting overdue payments",
  ar_invoice_entry: "Entering customer invoices",
  ar_invoice_send: "Sending invoices to customers",
  cash_application: "Applying customer payments",
  cash_remittance: "Remittances from customers",
  coa_cert_doc_request: "Certificates and document requests",
  customer_order_intake: "Taking in customer orders",
  customer_status_inquiry: "Customers asking where their order is",
  external_approval: "Approvals from outside",
  follow_ups: "Follow-ups you owe",
  internal_approval: "Approvals inside the company",
  label_artwork: "Labels and artwork",
  mail_thread: "Email threads",
  mc_question: "Questions in Mission Control",
  meeting_admin: "Meetings and scheduling",
  message_todos: "To-dos from messages",
  other_external: "Other outside requests",
  other_internal: "Other requests from colleagues",
  production_materials_internal: "Materials for production",
  purchase_order_to_supplier: "Placing purchase orders",
  qc_hold_release_internal: "QC holds and releases",
  quote_pricing: "Quotes and pricing",
  reporting: "Reports",
  rnd_sample_project: "R&D samples and projects",
  rnd_status_update: "R&D status updates",
  routine_update: "Routine updates",
  shipment_posting: "Posting shipments",
  shipping_freight: "Shipping and freight",
  supplier_eta_receiving: "Supplier ship dates and receiving",
  teams_chat: "Teams chats",
  teams_group: "Teams group chats",
};
const ROLE: Record<string, string> = {
  customer_service: "Customer service", finance: "Finance", owner: "Leadership", payables: "Payables",
  production_planning: "Production planning", purchasing: "Purchasing", quality: "Quality", receivables: "Receivables", rnd: "R&D",
};
const MODE: Record<string, string> = { off: "Off", dry_run: "Watching", shadow: "Watching", confirm: "Prepares, you confirm", auto: "Does it by itself" };

type WRow = { role: string; person: string | null; workflow: string; n: number; state: string; open_items: number; last_run: string | null; fresh?: { judged: number; matched: number } | null };

export function YourJob() {
  const area = useLoad<AutopilotArea>((s) => getAutopilot(s), []);
  if (area.error) return <p className="text-[14px] text-[var(--w-ink-2)]">{plainError(area.error)}</p>;
  if (!area.data) return <p className="text-[14px] text-[var(--w-ink-3)]">Reading what your job covers</p>;
  const a = area.data as unknown as { people?: { you: boolean; name: string; roles: string[] }[]; workflows?: WRow[]; outcomes?: { items: number; accepted: number; edited: number; rejected: number; ignored: number; waiting: number; ignored_reasons?: Record<string, number> } };
  const me = (a.people ?? []).find((p) => p.you);
  const roles = (me?.roles ?? []).filter((r) => !r.startsWith("person:"));
  const rows = (a.workflows ?? []).filter((w) => roles.includes(w.role));
  const byRole = roles.map((r) => ({ role: r, rows: rows.filter((w) => w.role === r).sort((x, y) => y.n - x.n) }));
  const o = a.outcomes;
  const handledYourself = o?.ignored_reasons ? Object.entries(o.ignored_reasons).filter(([k]) => k.startsWith("acted_without_it")).reduce((n, [, v]) => n + v, 0) : 0;

  return (
    <div className="grid gap-10 lg:grid-cols-[minmax(0,1fr)_340px]" data-testid="desk-job">
      <div className="min-w-0 space-y-8">
        <header className="space-y-2">
          <h2 className="text-[20px] font-semibold tracking-[-0.01em] text-[var(--w-ink)]">{roles.length ? `Your job: ${roles.map((r) => ROLE[r] ?? r).join(", ")}` : "Your job"}</h2>
          <p className="max-w-[70ch] text-[15px] leading-7 text-[var(--w-ink-2)]">
            The kinds of work your roles bring in, and how much of each Assist does for you now. Turn any of them up as Assist earns it: watching, then preparing for your confirm, then doing it by itself.
          </p>
        </header>
        {byRole.map(({ role, rows: rs }) => (
          <section key={role} className="space-y-2">
            <h3 className="text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--w-ink-3)]">{ROLE[role] ?? role}</h3>
            {rs.length === 0 ? <p className="text-[14px] text-[var(--w-ink-3)]">Nothing seen for this role yet.</p> : (
              <table className="w-full border-separate border-spacing-0 overflow-hidden rounded-[12px] border border-[var(--w-line)] bg-white text-[14px]">
                <thead>
                  <tr className="text-left text-[12px] text-[var(--w-ink-3)]">
                    <th className="px-4 py-2.5 font-medium">Work</th>
                    <th className="px-4 py-2.5 font-medium">Assist now</th>
                    <th className="px-4 py-2.5 text-right font-medium">Seen</th>
                    <th className="px-4 py-2.5 text-right font-medium">Right when checked</th>
                    <th className="px-4 py-2.5 text-right font-medium">Open</th>
                  </tr>
                </thead>
                <tbody>
                  {rs.map((w) => (
                    <tr key={`${w.role}:${w.workflow}`} className="border-t border-[var(--w-line)]">
                      <td className="border-t border-[var(--w-line)] px-4 py-2.5 text-[var(--w-ink)]">{WORK[w.workflow] ?? w.workflow.replace(/_/g, " ")}</td>
                      <td className="border-t border-[var(--w-line)] px-4 py-2.5 text-[var(--w-ink-2)]">{MODE[w.state] ?? w.state}</td>
                      <td className="border-t border-[var(--w-line)] px-4 py-2.5 text-right tabular-nums text-[var(--w-ink-2)]">{w.n}</td>
                      <td className="border-t border-[var(--w-line)] px-4 py-2.5 text-right tabular-nums text-[var(--w-ink-2)]">{w.fresh && w.fresh.judged ? `${w.fresh.matched} of ${w.fresh.judged}` : "not checked"}</td>
                      <td className="border-t border-[var(--w-line)] px-4 py-2.5 text-right tabular-nums text-[var(--w-ink-2)]">{w.open_items || ""}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
        ))}
      </div>
      <aside className="space-y-4">
        {o && (
          <section className="space-y-3 rounded-[12px] border border-[var(--w-line)] bg-white p-5">
            <h3 className="text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--w-ink-3)]">How Assist's help landed</h3>
            <p className="text-[15px] leading-7 text-[var(--w-ink)]">
              Assist prepared {o.items.toLocaleString()} things for you. You used {o.accepted + o.edited}, turned down {o.rejected}, and handled {handledYourself.toLocaleString()} yourself before looking at what it prepared.
            </p>
            <p className="text-[13px] leading-5 text-[var(--w-ink-3)]">That last number is the work Assist should be taking off you. It means it prepared the right thing too late, or in the wrong place.</p>
          </section>
        )}
        <p className="text-[13px] text-[var(--w-ink-3)]">Checked {ago((a as unknown as { checked_at?: string }).checked_at)}</p>
      </aside>
    </div>
  );
}
