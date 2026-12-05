// The 12-05 walk of record pages reached from sources: each defect a rule about how a kind of
// value or source is shown, checked on the page as a person sees it (real shapes, made-up values).
import { cleanup, render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  searchFiles: vi.fn(async () => ({ items: [] })),
  documentFiles: vi.fn(async () => ({ items: [] })),
}));

import { SourceDocument } from "./source-view";
import { EmailPage, messagePeople } from "./email-page";
import { PossiblyRelated } from "./object-view";
import { SystemCode } from "./ui/glyphs";
import { allDayWhen, plannerPriority, readableFields, withoutEmptyHeadings } from "./source-fields";
import { cleanMessageText } from "./comms/clean-message";
import type { SourceRecords, SourceView } from "@/lib/types";

afterEach(cleanup);

const view = (over: Partial<SourceView>): SourceView =>
  ({ handle: "x://1", system: "File", label: "Record", kind: "record", title: "", text: null, fields: {}, as_of: null, ...over }) as SourceView;

const page = (v: SourceView) => render(<SourceDocument view={v} text={v.text ?? ""} wide />);

describe("record pages reached from sources (12-05 walk)", () => {
  it("names a system with no short code in full, never cut to six letters", () => {
    render(<SystemCode system="Calendar" />);
    expect(screen.getByText("Calendar")).toBeInTheDocument();
    cleanup();
    render(<SystemCode system="Unheard Of Source" />);
    expect(screen.getByText("Unheard Of Source")).toBeInTheDocument();
  });

  it("shows an all-day event as its days, never instants shifted into the evening before", () => {
    page(view({ system: "Calendar", label: "Calendar event", title: "Order 100 cases",
      fields: { subject: "Order 100 cases", all_day: "true", start_date: "2023-11-01", end_date: "2023-11-01", organizer: "a@x.com", online_meeting: "no" } }));
    const sheet = screen.getByTestId("source-fields");
    expect(sheet).toHaveTextContent("When1 Nov 2023, all day");
    // one curated field never stands alone: the sheet is filled from the rest
    expect(sheet).toHaveTextContent("Organizera@x.com");
    expect(sheet).not.toHaveTextContent(/8:00 PM|Start at|End at|31 Oct/);
    expect(screen.getByTestId("source-document")).toHaveTextContent("Online meetingNo");
    expect(allDayWhen("2023-11-01", "2023-11-03")).toBe("1-3 Nov 2023, all day");
    expect(allDayWhen("2023-12-31", "2024-01-01")).toBe("31 Dec 2023 - 1 Jan 2024, all day");
  });

  it("reads a Planner task's priority in Planner's words, drops an empty template and a bare id", () => {
    page(view({ system: "Planner", label: "Planner task", title: "Material: TEST",
      fields: { title: "Material: TEST", priority: "7", description: "Material: MOQ: LT: Current Usage: Formula Cost:",
        created_by: "Ricardo Savelli Fuzito", completed_by: "bdc76b9a-c264-41dd-97e0-710034ed760d", percent_complete: "100" } }));
    const doc = screen.getByTestId("source-document");
    expect(doc).toHaveTextContent("PriorityMedium");
    expect(doc).toHaveTextContent("Created byRicardo Savelli Fuzito");
    expect(doc).toHaveTextContent("Percent complete100%");
    expect(doc).not.toHaveTextContent("MOQ:");
    expect(doc).not.toHaveTextContent("bdc76b9a");
    expect(["0", "1", "3", "5", "9", "10", "11", "x"].map((p) => plannerPriority(p))).toEqual(["Urgent", "Urgent", "Important", "Medium", "Low", "Low", null, null]);
  });

  it("keeps a heading text that has a value; only a text of empty headings is empty", () => {
    expect(withoutEmptyHeadings("Material: MOQ: LT: Current Usage: Formula Cost:")).toBe("");
    expect(withoutEmptyHeadings("Material: Glycerin\nMOQ:\nLT: 4 weeks")).toBe("Material: Glycerin\nLT: 4 weeks");
    expect(withoutEmptyHeadings("Please call: the supplier is late")).toBe("Please call: the supplier is late");
    expect(withoutEmptyHeadings("Meeting at 10:30")).toBe("Meeting at 10:30");
  });

  it("shows a SharePoint list item's columns as fields, people by name, no e-tag and no JSON", () => {
    page(view({ handle: "sharepoint-list://site/list/599@v", system: "File", label: "Document", title: "SharePointListItem",
      external_url: "https://sp.example/Lists/Bins/599_.000",
      fields: {
        web_url: "https://sp.example/Lists/Bins/599_.000",
        e_tag: '"b33ec316-f838-4214-86e6-cb106f414a27,1"',
        fields: '{"Title":"Bin move 599","field_5":"Put Away","@odata.etag":"\\"x\\"","Qty":"2.0"}',
        created_by: '{"user":{"displayName":"Ricardo Savelli Fuzito","email":"ricardo@x.com","id":"bdc76b9a-c264-41dd-97e0-710034ed760d"}}',
        content_type: '{"id":"0x0100D6564E","name":"Item"}',
      } }));
    expect(screen.getByTestId("source-title")).toHaveTextContent("Bin move 599");
    const doc = screen.getByTestId("source-document");
    expect(doc).toHaveTextContent("SharePoint list item");
    expect(doc).toHaveTextContent("Created byRicardo Savelli Fuzito");
    expect(doc).toHaveTextContent("Field 5Put Away");
    expect(doc).toHaveTextContent("Qty2.0");
    expect(doc).not.toHaveTextContent(/[{}"]|E tag|b33ec316|odata/);
    // the page's own "Open in SharePoint" link is not repeated as a field
    expect(doc).not.toHaveTextContent("Web URL");
  });

  it("names a JSON value it cannot read as nothing, never prints it", () => {
    expect(readableFields("File", { blob: '{"a":1,"b":{"c":2}}', ok: "fine" })).toEqual({ ok: "fine" });
    expect(readableFields("File", { people: '[{"displayName":"A B"},{"name":"C D"}]' })).toEqual({ people: "A B, C D" });
  });

  it("titles a Teams message by its sender and first words, never by the channel it sits in", () => {
    page(view({ handle: "teams-channel://t/c/1@v", system: "Teams", label: "Teams message", title: "General", text: "Can you check the aloe CoA before Friday please, it came in late",
      fields: { sender: "Stephen Alton", chat_topic: "General", chat_type: "channel" } }));
    expect(screen.getByTestId("source-title")).toHaveTextContent("Stephen Alton: Can you check the aloe CoA before Friday please, it came in…");
    cleanup();
    page(view({ handle: "teams-channel://t/c/2@v", system: "Teams", label: "Teams message", title: "Q4 pricing", text: "hi",
      fields: { sender: "Stephen Alton", chat_topic: "General" } }));
    expect(screen.getByTestId("source-title")).toHaveTextContent("Q4 pricing");
  });

  it("prints a link once when its bracketed copy is cut off at the end of the stored text", () => {
    const body = "Run: https://github.com/o/r/actions/runs/47519017925<https://can01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fgithub.com&data=05%7C02";
    expect(cleanMessageText(body)).toBe("Run: https://github.com/o/r/actions/runs/47519017925");
    expect(cleanMessageText("See https://a.com/x<https://a.com/x> now")).toBe("See https://a.com/x now");
  });

  it("lists each person on an email once with every role, never a company's domain", () => {
    const rec = (type: string, label: string, link: string | null) => ({ record: { object_id: `${type}:${label}`, type, label, open_url: `/object/${type}/${label}` }, how: "linked", link, system_link: false, repeats: 1 });
    const rows = [rec("Person", "atlascontainers.com", "Email addressed to person"), rec("Person", "ross@petrasoap.com", "Email sent by person")] as unknown as NonNullable<SourceRecords["records"]>;
    const people = messagePeople("joetabone@atlascontainers.com", ["ross@petrasoap.com", "JoeTabone@atlascontainers.com"], ["bj@atlascontainers.com"], rows);
    expect(people.map((p) => [p.address, p.roles.join(", ")])).toEqual([
      ["joetabone@atlascontainers.com", "Sent it, To"],
      ["ross@petrasoap.com", "To"],
      ["bj@atlascontainers.com", "Cc"],
    ]);
    expect(people[1].href).toBe("/object/Person/ross@petrasoap.com");
    expect(people.some((p) => /^atlascontainers/.test(p.address))).toBe(false);
  });

  it("names a linked record in full on the email page, wrapping rather than cut", () => {
    const H = "graph-mail://mb/M@1";
    const v = view({ handle: H, system: "Email", label: "Email message", title: "Update on PO # 5482",
      fields: { "row.subject": "Update on PO # 5482", "row.from": "joetabone@atlascontainers.com", "row.to": '["ross@petrasoap.com"]' } });
    const got = { handle: H, served: true, truncated: false, records: [
      { record: { object_id: "PO:1", type: "PurchaseOrder", label: "PO100414", open_url: "/po/1" }, how: "linked", link: "Email mentions purchase order", system_link: false, repeats: 1 },
      { record: { object_id: "Person:d", type: "Person", label: "atlascontainers.com", open_url: "/p/d" }, how: "linked", link: "Email addressed to person", system_link: false, repeats: 1 },
    ] } as unknown as SourceRecords;
    render(<EmailPage view={v} body={<p />} recordsGot={got} thread={[]} extUrl={null} extLabel="" />);
    const panel = screen.getByTestId("email-details");
    const po = within(panel).getByText("PO 100414");
    expect(po.className).not.toMatch(/\btruncate\b/);
    expect(panel).not.toHaveTextContent("atlascontainers.com");
    expect(within(panel).getByText("Joetabone")).toHaveAttribute("title", "joetabone@atlascontainers.com");
  });

  it("says plainly that other files mention a record and are hidden", () => {
    render(<PossiblyRelated items={[]} leftOut={5} />);
    expect(screen.getByTestId("system-files-left-out")).toHaveTextContent("5 other files mention it (logs and program files, hidden)");
  });
});
