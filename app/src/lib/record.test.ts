import { describe, expect, it } from "vitest";
import { missingText } from "@/components/answer-parts";
import { humanizeIsoTimestamps } from "./format";
import { factMap, factValue, groupLinked, groupRelated, groupTimeline, isAccountingLinkGroup, isBlocked, linkSections, moneyText, plainLinkedHeading, recordHead } from "./record";
import type { LinkedItem, LinkGroup, LinkRef, ObjectPage, Source } from "./types";

const bc = (field: string): Source => ({ system: "BC", handle: "bc://production/c/purchaseOrders/1@e", label: "BC production", fields: { [field]: "x" } });
const fact = (text: string, field: string) => ({ text, sources: [bc(field)], check: "read_from_record" });
const base = { object_id: "o", complete: true, freshness: {}, status: { state: "late", text: "x", sources: [] } } as unknown as ObjectPage;

describe("record page head", () => {
  it("a late PO: number and supplier as the title, a lead sentence, two short badges, money with its currency", () => {
    const po: ObjectPage = {
      ...base,
      type: "PurchaseOrder",
      label: "106001",
      summary: "DSM; no supplier confirmation found yet",
      facts: [fact("Status (BC): Open", "bc_status"), fact("Total cost: 1,993.33 CAD", "total_cost"), fact("Vendor name: DSM", "vendor_name"), fact("Vendor number: V06110", "vendor_number"), fact("Currency: CAD", "currency")],
      related: [{ object_id: "s", type: "Supplier", label: "DSM", open_url: "/object/Supplier/s" }],
      trail: {
        kind: "purchase_order",
        title: "Evidence for 106001",
        trails: [
          {
            subject: { object_id: "o", type: "PurchaseOrder", label: "106001", open_url: "/o" },
            state: "late",
            days_late: 130,
            eta: { state: "no_confirmation_found", text: "No vendor confirmation found." },
            steps: [
              { kind: "due_date", title: "Expected on a line by 2026-06-24", check: "read_from_record" },
              { kind: "receipt", title: "Partial receipt: 1 of 18 KG", check: "read_from_record" },
            ],
            hidden_steps: 0,
            may_hide_more: false,
          },
        ],
      },
    } as unknown as ObjectPage;
    const h = recordHead(po);
    expect(h.title).toBe("PO 106001");
    expect(h.counterpart?.label).toBe("DSM");
    expect(h.subline).toBeNull();
    expect(h.lead).toBe("130 days late. DSM hasn't confirmed a date, and 1 of 18 kg has arrived.");
    expect(h.badges.map((b) => b.label)).toEqual(["130 days late", "No supplier confirmation found"]);
    // the lateness badge stays short; the ETA pill says the supplier's confirmation in full (it wraps)
    expect(h.badges[0].label.split(" ").length).toBeLessThanOrEqual(3);
    expect(h.stats.map((s) => [s.label, s.value])).toEqual([
      ["Total", "$1,993.33"],
      ["Needed by", "24 Jun 2026"],
      ["Received", "1 of 18 kg"],
    ]);
    expect(h.stats[0].caption).toBe("CAD");
    // no "(BC)", no "Fully received", no field dump: six chosen facts at most
    expect(h.keyFacts.filter((k) => k.value).map((k) => `${k.label}: ${k.value}`)).toEqual(["Status: Open", "Supplier: DSM (V06110)", "Currency: CAD"]);
  });

  it("says a partial receipt to 2 decimals, and several partial receipts as part arrived, never one line's figures as the PO's", () => {
    const withSteps = (steps: { kind: string; title: string }[]) =>
      ({ ...base, type: "PurchaseOrder", label: "106001", summary: "", facts: [], trail: { kind: "purchase_order", title: "t", trails: [{ subject: { object_id: "p", type: "PurchaseOrder", label: "106001", open_url: "/x" }, state: "late", days_late: 3, steps: steps.map((x) => ({ ...x, check: "read_from_record" })), hidden_steps: 0, may_hide_more: false }] } }) as unknown as ObjectPage;
    const one = recordHead(withSteps([{ kind: "receipt", title: "Partial receipt: 1.6904 of 2 KG" }]));
    expect(one.stats.find((x) => x.label === "Received")).toMatchObject({ value: "1.69 of 2 kg", caption: "85%" });
    const two = recordHead(withSteps([{ kind: "receipt", title: "Partial receipt: 1.6904 of 2 KG" }, { kind: "receipt", title: "Partial receipt: 0.4352 of 1 KG" }]));
    expect(two.stats.find((x) => x.label === "Received")).toMatchObject({ value: "Partly", caption: "2 receipts short of their lines" });
    expect(two.lead).toContain("part of it has arrived");
    expect(two.lead).not.toMatch(/1\.69|0\.43/);
  });

  it("a PO with no trail takes its lateness badge from its own status", () => {
    const po = { ...base, type: "PurchaseOrder", label: "90412", summary: "", facts: [], status: { state: "late", text: "Late by 12 days: due 17 Oct", sources: [] } } as unknown as ObjectPage;
    expect(recordHead(po).badges).toEqual([{ status: "late", label: "12 days late" }]);
  });

  it("a Draft PO says so; a status conflict is said in suspect violet", () => {
    const draft = { ...base, type: "PurchaseOrder", label: "106093", summary: "", facts: [fact("Status (BC): Draft", "bc_status")], status: { state: "missing", text: "Not on record yet: receipt", sources: [] } } as unknown as ObjectPage;
    expect(recordHead(draft).lead).toBe("Draft in Business Central; not sent to the supplier yet.");
    const conflicted = {
      ...draft,
      conflicts: [{ field: "status", values: [{ value: "Complete", trusted: false, why: "", source: { system: "Portal", handle: "api://x", label: "Portal purchase order" } }, { value: "Draft", trusted: false, why: "", source: bc("status") }] }],
    } as unknown as ObjectPage;
    const h = recordHead(conflicted);
    expect(h.lead).toBe("The Portal says Complete; Business Central says Draft. Check with Purchasing before acting.");
    expect(h.leadStatus).toBe("suspect");
  });

  it("a customer's codes are named by their system; another name is a key fact, not the header (owner walk C4)", () => {
    const portal = (field: string): Source => ({ system: "Portal", handle: "api://c/7", label: "Portal customer", fields: { [field]: "x" } });
    const c = {
      ...base, type: "Customer", label: "Unilever (K18)", summary: "Customer",
      facts: [{ text: "Code: KH", sources: [portal("code")], check: "read_from_record" }, { text: "Erp code: AQUIS12", sources: [portal("erp_code")], check: "read_from_record" }],
      conflicts: [{ field: "name", values: [{ value: "AQUIS KHAIRPEP", trusted: true, why: "", source: portal("name") }] }],
    } as unknown as ObjectPage;
    const h = recordHead(c);
    expect(h.title).toBe("Unilever (K18)");
    expect(h.subline).toBe("Customer Portal code KH · Account no. AQUIS12");
    expect(h.keyFacts.find((k) => k.label === "Also named")?.value).toBe("AQUIS KHAIRPEP");
  });

  it("a blocked customer says so first and prominently; an empty value is never printed", () => {
    const c = { ...base, type: "Customer", label: "Diversified", summary: "Customer", status: { state: "not_established", text: "Not established: no process", sources: [] }, facts: [fact("Blocked (BC): All", "bc_blocked"), fact("Balance due (BC): 0.00 CAD", "bc_balance_due"), fact("Credit limit (BC): 0", "bc_credit_limit"), fact("Currency: CAD", "currency"), fact("Erp code: C01100", "erp_code")] } as unknown as ObjectPage;
    const h = recordHead(c);
    expect(h.lead).toBe("Blocked in Business Central. No balance owing.");
    expect(h.badges).toEqual([{ status: "late", label: "Blocked" }]);
    expect(h.subline).toBe("Business Central no. C01100");
    expect(h.stats.find((s) => s.label === "Credit limit")?.value).toBe("No limit set");
    expect(h.keyFacts.find((k) => k.label === "Blocked")).toMatchObject({ value: "Blocked in Business Central", status: "late" });
    // "not established" says nothing
    expect(JSON.stringify(h)).not.toMatch(/not established/i);
    expect(isBlocked("")).toBe(false);
    expect(isBlocked("_x0020_")).toBe(false);
    expect(isBlocked("All")).toBe(true);
    const supplier = { ...base, type: "Supplier", label: "DSM", summary: "Supplier", facts: [fact("Blocked (BC): ", "bc_blocked"), fact("Balance (BC): 0.00 CAD", "bc_balance")], status: { state: "late", text: "Late by 130 days: planned arrival", sources: [] }, late_lines: [{ line: "PO number: 106001 (Business Central production)" }], related: [{ object_id: "p", type: "PurchaseOrder", label: "106001", open_url: "/p" }] } as unknown as ObjectPage;
    const s = recordHead(supplier);
    expect(s.lead).toBe("1 purchase order is late, by 130 days. Nothing is owed to DSM.");
    expect(s.keyFacts.find((k) => k.label === "Blocked")?.value).toBe("No");
    expect(s.badges).toEqual([]);
  });

  it("reads each fact by its field, whatever the label says", () => {
    const f = factMap([fact("Status (BC): Open", "bc_status")]);
    expect(f.get("status")).toMatchObject({ label: "Status", value: "Open" });
  });
});

describe("activity titles", () => {
  it("says what happened to which record, and repeats as a count of that kind", async () => {
    const { activityTitle } = await import("./record");
    expect(activityTitle("Required: sales order SO-FM-23", 1)).toBe("Customer order SO-FM-23 due");
    expect(activityTitle("Required: sales order SO-FM-23", 6)).toBe("6 customer orders due");
    expect(activityTitle("Posted: receipt 107057", 3)).toBe("3 receipts posted");
    expect(activityTitle("Email RE: Eucarol AGE C50 MB Inquiry received", 1)).toBe("RE: Eucarol AGE C50 MB Inquiry");
    // a thread's repeats keep their subject (PO4344's Activity read "RE ×3", 12-05)
    expect(activityTitle("Email RE: PO4344 received", 3)).toBe("RE: PO4344 ×3");
    expect(activityTitle("Email address changed", 1)).toBe("Email address changed");
    // an unknown verb stays as written, never guessed
    expect(activityTitle("Frobbed: thing 1", 2)).toBe("Frobbed: thing 1 ×2");
    expect(activityTitle("Order placed", 1)).toBe("Order placed");
  });
});

describe("record page lists", () => {
  it("groups messages by thread, activity by month with repeats collapsed, and related by type without type-named rows", () => {
    const mail = (label: string, at: string) => ({ kind: "email" as const, label, at, source: bc("x") });
    const t = groupLinked([mail("Quality Concerns", "2026-09-01"), mail("RE: Quality Concerns", "2026-09-03"), mail("FW: Quality Concerns", "2026-09-02"), mail("Other", "2026-08-01")]);
    expect(t.map((x) => [x.subject, x.count, x.latest])).toEqual([["Quality Concerns", 3, "2026-09-03"], ["Other", 1, "2026-08-01"]]);
    const ev = (title: string, at: string) => ({ title, at, system: "Portal" as const });
    const months = groupTimeline([...Array.from({ length: 40 }, (_, i) => ev(`Required: sales order SO-${i}`, "2025-03-21")), ev("Posted: order", "2025-04-02")]);
    expect(months.map((m) => [m.month, m.rows.map((r) => r.count)])).toEqual([["April 2025", [1]], ["March 2025", [40]]]);
    const rel = groupRelated([
      { object_id: "1", type: "PurchaseOrderLine", label: "PO line", open_url: "" },
      { object_id: "2", type: "Receipt", label: "Receipt", open_url: "" },
      { object_id: "3", type: "Document", label: "2026091006454040.pdf", open_url: "" },
      { object_id: "4", type: "Document", label: "2026091006454040.pdf", open_url: "" },
    ]);
    expect(rel.find((g) => g.type === "Document")?.items).toHaveLength(1);
    expect(rel.find((g) => g.type === "Document")?.items[0].times).toBe(2);
    expect(rel.find((g) => g.type === "Receipt")?.items).toHaveLength(0);
  });

  it("says a missing item as a task with its owner last, without repeating the record's name", () => {
    expect(
      missingText({ what: "Supplier confirmation of Purchase order 106001", where_it_would_live: "Ask Purchasing. Supplier confirmation: Not found yet; not fully searched: Mail, SharePoint" }, "106001"),
    ).toBe("Supplier confirmation: not found yet; Mail and SharePoint aren't fully searched. Ask Purchasing.");
    expect(missingText({ what: "A new ship date", where_it_would_live: "supplier email" })).toBe("A new ship date. Supplier email.");
  });
});

describe("plain words for gaps and money in prose", () => {
  it("says the server's plumbing gaps as a reader would, and prose amounts with their currency", async () => {
    const { proseMoney } = await import("./format");
    expect(missingText({ what: "projection", where_it_would_live: "schema drift" })).toBe(
      "Some records are in an older format and may be incomplete. The Workbench team can refresh them.",
    );
    // a stale read says which system's data may be out of date, never "the Portal. Stale source."
    expect(missingText({ what: "the Portal", where_it_would_live: "stale source" })).toBe("Portal data is out of date.");
    expect(missingText({ what: "Business Central", where_it_would_live: "stale source" })).toBe("Business Central data is out of date.");
    expect(missingText({ what: "A value the question asks for", where_it_would_live: "conflicting sources" })).toBe("Part of what you asked: the sources disagree on it.");
    expect(proseMoney("is in Draft and totals 9680 USD.")).toBe("is in Draft and totals $9,680.00 USD.");
    expect(proseMoney("a total of 14,611.33 CAD due")).toBe("a total of $14,611.33 CAD due");
    // a bare number or a PO number is never money
    expect(proseMoney("PO 106093 has 10000 units")).toBe("PO 106093 has 10000 units");
  });
});

describe("factValue", () => {
  it("writes a fact's date like every other date and leaves anything else", () => {
    expect(factValue("Oct 28, 2026")).toBe("28 Oct 2026");
    expect(factValue("2026-06-24")).toBe("24 Jun 2026");
    expect(factValue("P-008864")).toBe("P-008864");
    expect(factValue("25,113.600 USD")).toBe("$25,113.60 USD");
    expect(factValue("Foo 28, 2026")).toBe("Foo 28, 2026");
  });

  it("decodes Business Central escapes the way a field value does, and a blank enum reads empty", () => {
    expect(factValue("Sales_x0020_Shipment")).toBe("Sales Shipment");
    expect(factValue("Purchase_x0020_Receipt")).toBe("Purchase Receipt");
    expect(factValue("_x0020_")).toBe("");
    expect(factValue("_x0032_026-06-24")).toBe("24 Jun 2026");
    expect(factValue("Sales_x00zz_X")).toBe("Sales_x00zz_X");
    expect(factValue("P-008864")).toBe("P-008864");
  });
});

describe("messages and documents", () => {
  it("leaves out a mail's inline pictures and keeps real attachments", () => {
    const src = { system: "Email", handle: "h", label: "Email", open_url: "" };
    const items = ["image006.png", "Outlook-x1y2.jpg", "EUCAROL TDS.pdf", "image of label v2.png"].map((label) => ({ kind: "document", label, source: src })) as LinkedItem[];
    expect(groupLinked(items).map((t) => t.subject).sort()).toEqual(["EUCAROL TDS", "image of label v2"]);
  });
});

describe("a record's own number", () => {
  it("names a shipment by its shipment number and keeps the order it ships beneath", () => {
    const facts = ["Shipment number: SH1000085942", "Ship date: Nov 12, 2026"].map((text) => ({ text, sources: [] }));
    const sh = { object_id: "Shipment:x:1", type: "Shipment", label: "OR1000154433, shipment", summary: "", status: null, facts, freshness: {} } as unknown as ObjectPage;
    const h = recordHead(sh);
    expect([h.title, h.subline]).toEqual(["SH1000085942", "OR1000154433, shipment"]);
    // a label that already carries it is left alone
    expect(recordHead({ ...sh, label: "SH1000085942" } as ObjectPage).title).toBe("SH1000085942");
  });
});

describe("a supplier's last message", () => {
  it("is read from the dated mail in its activity when the linked documents carry no date", () => {
    const src = { system: "Email", handle: "graph-mail://b/m@c", label: "Email", open_url: "/source?h=m" };
    const sup = { object_id: "Supplier:x:1", type: "Supplier", label: "Lamberti", summary: "", status: null, facts: [], freshness: {},
      linked: [{ kind: "document", label: "image006.png", source: src }],
      timeline: [{ at: "2026-11-05T10:00:00Z", system: "Email", title: "Email RE: Eucarol inquiry received", source: src }, { at: "2026-11-10T10:00:00Z", system: "Email", title: "Email RE: Eucarol inquiry received", source: src }] } as unknown as ObjectPage;
    const last = recordHead(sup).stats.find((x) => x.label === "Last message");
    expect(last?.value).toMatch(/^10 Nov/);
    expect(last?.caption).toBe("Eucarol inquiry");
  });

  it("is the account summary's newest message, never an older one the page happens to list", () => {
    const src = { system: "Email", handle: "graph-mail://b/new@c", label: "Email", open_url: "/source?h=new" };
    const old = { system: "Email", handle: "graph-mail://b/old@c", label: "Email", open_url: "/source?h=old" };
    const sup = { object_id: "Supplier:x:2", type: "Supplier", label: "Azelis", summary: "", status: null, facts: [], freshness: {},
      linked: [{ kind: "email", label: "RE: 2021 quote", at: "2021-05-11T10:00:00Z", source: old }],
      related: [{ object_id: "p", type: "PurchaseOrder", label: "106001", open_url: "/p" }],
      supplier: { orders_total: 326, drafts: 12, pilot: 12, last_message: { kind: "email", label: "RE: COA for lot 558", at: "2026-12-01T14:00:00Z", source: src }, not_established: [] } } as unknown as ObjectPage;
    const h = recordHead(sup);
    const last = h.stats.find((x) => x.label === "Last message");
    expect(last?.value).toMatch(/^1 Dec/);
    expect(last?.source?.handle).toBe("graph-mail://b/new@c");
    const pos = h.stats.find((x) => x.label === "POs on record");
    expect(pos?.value).toBe("326");
    // pilot orders are left out of the 326 (said beside it, never added); drafts are apart
    expect(pos?.caption).toBe("12 BC pilot left out, plus 12 drafts");
    expect(h.lead).toContain("326 orders on record");
  });

  it("says what the summary could not read, never 0 or None found", () => {
    const sup = { object_id: "Supplier:x:3", type: "Supplier", label: "Farbe", summary: "", status: null, facts: [], freshness: {},
      related: [{ object_id: "p", type: "PurchaseOrder", label: "1", open_url: "/p" }],
      supplier: { orders_total: null, last_message: null, not_established: ["Purchase orders: could not be counted", "Last message: could not be read (timeout)"] } } as unknown as ObjectPage;
    const h = recordHead(sup);
    expect(h.stats.find((x) => x.label === "POs on record")?.value).toBe("Not counted");
    expect(h.stats.find((x) => x.label === "Last message")?.value).toBe("Not read");
  });

  it("says None found when the account summary read the mail and found none", () => {
    const sup = { object_id: "Supplier:x:4", type: "Supplier", label: "Quiet Co", summary: "", status: null, facts: [], freshness: {},
      supplier: { orders_total: 0, last_message: null, not_established: [] } } as unknown as ObjectPage;
    const h = recordHead(sup);
    expect(h.stats.find((x) => x.label === "Last message")?.value).toBe("None found");
    expect(h.stats.find((x) => x.label === "POs on record")?.value).toBe("0");
  });
});

describe("a record without a page design of its own", () => {
  it("says a value once when two fields of one name carry it, and keeps equal amounts apart", () => {
    const facts = ["Lot number: 558-G-3", "Lot text: 558-G-3", "Total tax: 0.00 CAD", "Total amount: 0.00 CAD", "Quantity ordered: 5", "Quantity received: 5"].map((text) => ({ text, sources: [] }));
    const lot = { object_id: "Lot:x:1", type: "Lot", label: "Lot 558-G-3", summary: "", status: null, facts, freshness: {} } as unknown as ObjectPage;
    expect(recordHead(lot).keyFacts.map((k) => k.label)).toEqual(["Lot number", "Total tax", "Total amount", "Quantity ordered", "Quantity received"]);
  });
});

describe("links by link kind", () => {
  const ref = (type: string, id: string, label: string, extra: Partial<LinkRef> = {}): LinkRef => ({ object_id: `${type}:x:${id}`, type, label, open_url: `/object/${type}/${id}`, evidence: [], ...extra });
  const group = (link_type: string, type: string, role: LinkGroup["role"], words: string, records: LinkRef[], count?: number): LinkGroup => ({
    link_type,
    direction: "reverse",
    name: words.toLowerCase(),
    words,
    type,
    role,
    count: count ?? records.length,
    records,
  });
  const mail: Source = { system: "Email", handle: "graph-mail://box/m1@c1", label: "Email", open_url: "/source?h=m1" };
  const links: LinkGroup[] = [
    group("SalesOrder.ordered_by", "Customer", "customer", "Ordered by", [ref("Customer", "c1", "Acme Foods")]),
    group("SalesInvoice.bills", "SalesInvoice", "fulfilment", "Invoices", [ref("SalesInvoice", "i1", "PSI-9", { evidence: [mail] })]),
    group("Shipment.ships", "Shipment", "fulfilment", "Shipments", [ref("Shipment", "s1", "SH-4", { tier: "lead" })], 14),
    group("SalesOrderLine.line_of", "SalesOrderLine", "related", "Lines", [ref("SalesOrderLine", "l1", "Order line")]),
    group("SalesOrder.mentioned_in_meeting_note", "MeetingNote", "related", "Mentioned in meeting note", [ref("MeetingNote", "n1", "Weekly ops")]),
    group("Quote.converted_to", "Quote", "related", "Quotes", [ref("Quote", "q1", "Q-7")]),
    group("SalesOrder.created_from_quote", "Quote", "related", "Created from quote", [ref("Quote", "q2", "Q-8")]),
  ];

  it("shows a document's rows that all carry its number as one row with a count", () => {
    const rows = [1, 2, 3].map((i) => ref("RelSageArPjd", `p${i}`, "IN1000180804"));
    const got = linkSections({ type: "SalesInvoice", links: [{ ...group("RelSageArPjd.invoice", "RelSageArPjd", "related", "Rows", [...rows, ref("RelSageArPjd", "p9", "IN1000180805")]), type_label: "AR posted transaction line" }] });
    expect(got.linked[0].records.map((r) => [r.label, r.times ?? 1])).toEqual([["IN1000180804", 3], ["IN1000180805", 1]]);
    // two curated records of one name (two lots) stay two rows, each opening its own page
    const lots = linkSections({ type: "Item", links: [group("Lot.of_item", "Lot", "related", "Lots", [ref("Lot", "a", "L-1"), ref("Lot", "b", "L-1")])] });
    expect(lots.linked[0].records.map((r) => r.object_id)).toEqual(["Lot:x:a", "Lot:x:b"]);
    // one message in three mailboxes, one PDF attached to two mails: one row each, ×n, by
    // their content key; two different files of one name stay two rows
    const copies = (type: string, id: string, label: string, content?: string) => ({ ...ref(type, id, label), ...(content ? { content } : {}) });
    const mail = linkSections({ type: "PurchaseOrder", links: [group("Email.mentions", "Email", "related", "Mail", [copies("Email", "m1", "RE: PO4344", "internet_message_id:a@x"), copies("Email", "m2", "RE: PO4344", "internet_message_id:a@x"), copies("Email", "m3", "RE: PO4344", "internet_message_id:a@x"), copies("Email", "m4", "RE: PO4344", "internet_message_id:b@x")])] });
    expect(mail.linked[0].records.map((r) => [r.object_id, r.times ?? 1])).toEqual([["Email:x:m1", 3], ["Email:x:m4", 1]]);
    const files = linkSections({ type: "PurchaseOrder", links: [group("Attachment.mentions", "Attachment", "related", "Files", [copies("Attachment", "f1", "POD.pdf", "content_sha256:1"), copies("Attachment", "f2", "POD.pdf", "content_sha256:1"), copies("Attachment", "f3", "POD.pdf", "content_sha256:2")])] });
    expect(files.linked[0].records.map((r) => [r.object_id, r.times ?? 1])).toEqual([["Attachment:x:f1", 2], ["Attachment:x:f3", 1]]);
  });

  it("heads a raw table's group with its business name, never the table code", () => {
    const raw = { ...group("RelSageArIbh.customer", "RelSageArIbh", "related", "Sage ar ibh rows by idcust", [ref("RelSageArIbh", "r1", "IN1000180707")]), type_label: "AR invoice entry" };
    const got = linkSections({ type: "Customer", links: [raw] });
    expect(got.linked.map((s) => s.heading)).toEqual(["AR invoice entry"]);
  });

  it("puts shipments and invoices in their section and every other link kind in the linked list", () => {
    const got = linkSections({ type: "SalesOrder", links });
    expect(got.fulfilment.map((s) => [s.heading, s.records.map((r) => r.label)])).toEqual([
      ["Sales invoice", ["PSI-9"]],
      ["Shipment", ["SH-4"]],
    ]);
    expect(got.fulfilment[0].records[0].evidence).toEqual([mail]);
    // the customer is the header's; lines named only by their type say nothing; a link kind
    // the app has never seen lands in the list; two links to one type say their words
    expect(got.linked.map((s) => s.heading)).toEqual(["Meeting note", "Quote · quotes", "Quote · created from quote"]);
  });

  it("keeps the customer on another record's page and leaves out what the header names", () => {
    const got = linkSections({ type: "Shipment", links }, "Quote:x:q1");
    expect(got.linked.map((s) => s.heading)).toContain("Customer");
    expect(got.linked.flatMap((s) => s.records.map((r) => r.label))).not.toContain("Q-7");
  });

  it("leaves out a customer's orders, which have their own table", () => {
    const got = linkSections({ type: "Customer", links: [group("SalesOrder.ordered_by", "SalesOrder", "related", "Orders", [ref("SalesOrder", "o1", "SO-1")])] });
    expect(got.linked).toEqual([]);
  });

  it("a record without links shows none", () => {
    expect(linkSections({ type: "SalesOrder" })).toEqual({ fulfilment: [], linked: [] });
  });

  it("a sales order's details open the record each value is read from", () => {
    const src: Source = { system: "BC", handle: "bc://production/c/salesOrders/so1@e1", label: "BC sales order", fields: { external_document_number: "PO-55" } };
    const obj = { object_id: "SalesOrder:bc.sales_orders:so1", type: "SalesOrder", label: "SO-1", summary: "", status: { state: "read", text: "", sources: [] }, facts: [{ text: "External document number: PO-55", sources: [src], check: "read_from_record" }] } as unknown as ObjectPage;
    const fact = recordHead(obj).keyFacts.find((k) => k.value === "PO-55");
    expect(fact?.source).toEqual(src);
  });

  it("maps internal Sage accounting labels to plain English and classifies accounting sub-tables for folding", () => {
    expect(plainLinkedHeading("AR customer period statistics")).toBe("Customer period totals");
    expect(plainLinkedHeading("AR customer optional field")).toBe("Customer custom fields");
    expect(plainLinkedHeading("AR open document journal line")).toBe("Receivables journal entries");
    expect(plainLinkedHeading("AR customer optional field · custom")).toBe("Customer custom fields · custom");
    expect(plainLinkedHeading("Sales invoice")).toBe("Sales invoice");

    expect(isAccountingLinkGroup({ type: "RelSageArStcus", type_label: "AR customer period statistics" }, "AR customer period statistics")).toBe(true);
    expect(isAccountingLinkGroup({ type: "RelSageArCuso", type_label: "AR customer optional field" }, "AR customer optional field")).toBe(true);
    expect(isAccountingLinkGroup({ type: "RelSageArObp", type_label: "AR open document journal line" }, "AR open document journal line")).toBe(true);
    expect(isAccountingLinkGroup({ type: "SalesOrder" }, "Customer order")).toBe(false);
    expect(isAccountingLinkGroup({ type: "Quote" }, "Quote")).toBe(false);
  });

  it("humanizes raw ISO microsecond timestamps in server warning banners", () => {
    const out = humanizeIsoTimestamps("the matters were last re-checked 2026-11-25T15:59:02.170055+00:00");
    expect(out).not.toContain("2026-11-25T15:59:02");
    expect(out).toMatch(/the matters were last re-checked .*ET$/);
  });
});

describe("an amount whose currency the document does not state", () => {
  it("keeps the server's wording and never adds a currency", () => {
    expect(moneyText("1,234.50 $ (currency not stated)", "CAD")).toBe("1,234.50 $ (currency not stated)");
    expect(moneyText("1,234.50 USD (from vendor record)", "CAD")).toBe("1,234.50 USD (from vendor record)");
  });
  it("leaves a bare amount bare", () => {
    expect(moneyText("1993.33")).toBe("1993.33");
  });
});

describe("identifiers read as written", () => {
  it("a customer PO, an invoice or a lot number is a reference, never a figure; an amount is not", async () => {
    const { identifierLabel } = await import("./record");
    for (const l of ["Customer PO", "PO reference", "Invoice number", "Lot", "Order no", "Account code", "UPC"]) expect(identifierLabel(l)).toBe(true);
    for (const l of ["Total", "Amount due", "Quantity shipped", "Unit price", "Weight", "Invoice total", "Order value"]) expect(identifierLabel(l)).toBe(false);
  });

  it("a linked order with no number says so instead of a bare PO", async () => {
    const { recordLabel } = await import("./format");
    expect(recordLabel("PurchaseOrder", "PO")).toBe("PO (no number on record)");
    expect(recordLabel("PurchaseOrder", "PO100095")).toBe("PO 100095");
  });
});

describe("linked documents read by what they are", () => {
  it("a file name is said plainly and the same file saved twice is one row with a count", async () => {
    const { groupLinked, fileTitle } = await import("./record");
    expect(fileTitle("Invoice_106093_final.pdf")).toBe("Invoice 106093 final");
    expect(fileTitle("Re: Quote")).toBe("Re: Quote");
    expect(fileTitle("20261104221657521.pdf")).toMatch(/^Scan of .*2026.*, 22:16$/);
    expect(fileTitle("20261104225342999_0000.pdf")).toMatch(/^Scan of .*, 22:53$/);
    expect(fileTitle("2026110422.pdf")).toBe("2026110422");   // not a timestamp: as it is
    const doc = (label: string, at: string) => ({ kind: "document", label, at, source: { system: "SharePoint", handle: "h", label, fields: {} } }) as never;
    const t = groupLinked([doc("Invoice_106093.pdf", "2026-11-01T10:00:00Z"), doc("Invoice_106093 (1).pdf", "2026-11-02T10:00:00Z")]);
    expect(t.length).toBe(1);
    expect(t[0].count).toBe(2);
    expect(t[0].subject).toBe("Invoice 106093");
  });
});

describe("Wave 5 record head polish: Lot fields, Batch quantities, inline money, and phone cleanup", () => {
  it("surfaces Received date and Product name on Lot pages when present in facts", async () => {
    const { recordHead } = await import("./record");
    const lot = {
      object_id: 'Lot:portal.fm_receipt_raw_material.lotnoqc:{"id":12503}',
      type: "Lot",
      label: "Lot 1009828033",
      summary: "",
      status: { state: "read", text: "Read", sources: [] },
      freshness: {},
      complete: true,
      related: [{ object_id: "Product:portal:R-1623", type: "Product", label: "R-1623", open_url: "/object/Product/R-1623" }],
      facts: [
        { text: "Lot number: 1009828033", sources: [{ system: "Portal", handle: "api://p", label: "Lot", fields: { lot_number: "1009828033" } }] },
        { text: "Product name: Citrus Fragrance Oil 464934 (CS)", sources: [{ system: "Portal", handle: "api://p", label: "Lot", fields: { product_name: "Citrus Fragrance Oil 464934 (CS)" } }] },
        { text: "Received date: 2026-12-02", sources: [{ system: "Portal", handle: "api://p", label: "Lot", fields: { received_date: "2026-12-02" } }] },
        { text: "Expiry date: 2028-04-20", sources: [{ system: "Portal", handle: "api://p", label: "Lot", fields: { expiry_date: "2028-04-20" } }] },
        { text: "QC status: Quarantine", sources: [{ system: "Portal", handle: "api://p", label: "Lot", fields: { qc_status: "Quarantine" } }] },
      ],
    } as never;
    const h = recordHead(lot);
    expect(h.stats.find((s) => s.label === "Product")?.value).toBe("Citrus Fragrance Oil 464934 (CS)");
    expect(h.stats.find((s) => s.label === "Received")?.value).toContain("2 Dec 2026");
    expect(h.stats.find((s) => s.label === "Expires")?.value).toContain("20 Apr 2028");
  });

  it("formats Batch planned/produced quantities with commas, SalesOrder subtitle money, and trims trailing phone dots", async () => {
    const { recordHead } = await import("./record");
    const batch = {
      object_id: 'Batch:portal.app_batch_record:{"id":"b1"}',
      type: "Batch",
      label: "BC-26329A",
      summary: "",
      status: { state: "read", text: "Read", sources: [] },
      freshness: {},
      complete: true,
      facts: [
        { text: "Planned quantity: 4000.00 kg", sources: [{ system: "Portal", handle: "api://b", label: "Batch", fields: { planned_quantity: "4000.00 kg" } }] },
        { text: "Produced quantity: 3999.56 kg", sources: [{ system: "Portal", handle: "api://b", label: "Batch", fields: { produced_quantity: "3999.56 kg" } }] },
        { text: "Status: Realized", sources: [{ system: "Portal", handle: "api://b", label: "Batch", fields: { status: "Realized" } }] },
      ],
    } as never;
    const bh = recordHead(batch);
    expect(bh.stats.find((s) => s.label === "Planned")?.value).toBe("4,000 kg");
    expect(bh.stats.find((s) => s.label === "Produced")?.value).toBe("3,999.56 kg");

    const so = {
      object_id: 'SalesOrder:portal.sage_oe_order_header:{"orduniq":"1"}',
      type: "SalesOrder",
      label: "OR1000154584",
      summary: "Customer order OR1000154584 for Northwind Trading; ordered 2026-12-02; total 1645 CAD.",
      status: { state: "read", text: "Read", sources: [] },
      freshness: {},
      complete: true,
      facts: [
        { text: "Phone: (416) 743-1347 .", sources: [{ system: "Sage", handle: "api://s", label: "SO", fields: { phone: "(416) 743-1347 ." } }] },
      ],
    } as never;
    const sh = recordHead(so);
    expect(sh.subline).toContain("total CA$1,645.");
    expect(sh.keyFacts.find((k) => k.label === "Phone")?.value).toBe("(416) 743-1347");
  });
});
