import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { EmailPage } from "./email-page";
import type { SourceRecords, SourceView } from "@/lib/types";

const H = "graph-mail://mb/MSG@1";
vi.mock("@/lib/api", () => ({
  searchFiles: vi.fn(async (name: string) => ({
    items: [{ handle: `${H}#attachment=a1`, name, size: 2232551, content_type: "application/pdf", open_url: "/source?handle=x%23attachment%3Da1" }],
  })),
}));

const view = {
  handle: H, system: "Email", label: "Email message", kind: "record", title: "Re: aloe CoA", text: "Hey Team",
  as_of: "2026-12-04T22:11:26Z", access_label: "Viewing with full-read access", copy_note: "Copy from giulia@petrasoap.com's Outlook, captured 4 Dec 2026; not in your mailbox. It opens here as captured.", opens_copy: true,
  fields: { "row.subject": "Re: aloe CoA", "row.from": "luis@petrasoap.com", "row.to": '["joseph@petrasoap.com","ross@petrasoap.com"]', "row.cc": '["giulia@petrasoap.com"]', "row.sent_at": "2026-12-04T22:10:26Z", "row.mailbox_upn": "giulia@petrasoap.com" },
} as unknown as SourceView;
const rec = (type: string, label: string, link: string | null, how = "linked") => ({ record: { object_id: `${type}:${label}`, type, label, open_url: `/object/${type}/${label}` }, how, link, system_link: false, repeats: 1 });
const got = { handle: H, served: true, truncated: false, records: [
  rec("Email", "Re: aloe CoA", null, "from"), rec("Attachment", "CoA.pdf", "Attachment attached to"),
  rec("Person", "luis@petrasoap.com", "Email sent by person"), rec("Person", "joseph@petrasoap.com", "Email addressed to person"),
  rec("PurchaseOrder", "PO5563", "Email mentions"),
] } as unknown as SourceRecords;

describe("email page", () => {
  it("shows the subject as the title, sender, To, Cc and date, file chips and a clean panel without the self-reference", async () => {
    render(<EmailPage view={view} body={<p>Hey Team</p>} recordsGot={got} thread={[]} extUrl={null} extLabel="" />);
    expect(screen.getByTestId("source-title")).toHaveTextContent("Re: aloe CoA");
    expect(screen.getByTestId("email-header")).toHaveTextContent("Luis");
    expect(screen.getByTestId("email-header")).toHaveTextContent("luis@petrasoap.com");
    expect(screen.getByTestId("email-recipients")).toHaveTextContent(/To\s+Joseph, Ross/);
    expect(screen.getByTestId("email-recipients")).toHaveTextContent(/Cc\s+Giulia/);
    await waitFor(() => expect(screen.getByTestId("email-attachments")).toHaveTextContent(/CoA\.pdf\s*PDF · 2\.1 MB/));
    expect(screen.getByTitle("Open CoA.pdf")).toHaveAttribute("href", "/source?handle=x%23attachment%3Da1");
    const panel = screen.getByTestId("email-details");
    for (const h of ["Details", "People", "Records"]) expect(panel).toHaveTextContent(h);
    // the attachment shows once: a chip under the header, never again in the panel
    expect(panel).not.toHaveTextContent("Attachments");
    expect(panel).not.toHaveTextContent("CoA.pdf");
    expect(screen.getAllByText("CoA.pdf")).toHaveLength(1);
    expect(screen.getByTestId("source-copy-of-mailbox")).toHaveTextContent("Copy from giulia@petrasoap.com's Outlook, captured 4 Dec 2026; not in your mailbox. It opens here as captured."); // the record's own copy note, not the generic line
    expect(panel).not.toHaveTextContent("Read into");
    expect(panel).not.toHaveTextContent("full-read access"); // no access talk on the page
    expect(panel).not.toHaveTextContent("Email addressed to person");
    expect(panel).toHaveTextContent("Sent it");
    expect(screen.getByText("Joseph")).toHaveAttribute("title", "joseph@petrasoap.com");
    expect(panel).toHaveTextContent("PO 5563");
  });

  it("falls back to the mailbox line only without a copy note, and lists the cited fields", () => {
    render(<EmailPage view={{ ...view, copy_note: null } as unknown as SourceView} body={<p>Hey Team</p>} recordsGot={got} thread={[]} extUrl={null} extLabel="" cited={["row.subject", "row.sent_at"]} />);
    expect(screen.getByTestId("source-copy-of-mailbox")).toHaveTextContent("Copy from giulia@petrasoap.com's mailbox");
    expect(screen.getByTestId("email-cited")).toHaveTextContent("Cited: Subject, Sent at");
  });

  it("puts the page's Ask box at the foot of the message column, never in the details panel or across the page", () => {
    render(<EmailPage view={view} body={<p>Hey Team</p>} recordsGot={got} thread={[]} extUrl={null} extLabel="" below={<section data-testid="record-ask">ask</section>} />);
    const ask = screen.getByTestId("record-ask");
    const column = screen.getByTestId("email-body").parentElement!;
    expect(ask.parentElement).toBe(column);
    expect(ask.closest("article")).not.toBeNull();
    expect(screen.getByTestId("email-details").contains(ask)).toBe(false);
  });
});
