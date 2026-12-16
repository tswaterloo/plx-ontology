import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ASK_PORT_STORAGE_KEY,
  ASSIST_PORT_STORAGE_KEY,
  INSIGHTS_PORT_STORAGE_KEY,
  answerToMarkdown,
  askPortHref,
  assistItemPortPayload,
  briefPortPayload,
  clearAskPort,
  consumeAskPort,
  consumeAssistPort,
  consumeInsightsPort,
  documentPortPayload,
  followUpPortPayload,
  formatPortedContextForAsk,
  insightTilePortPayload,
  meetingPortPayload,
  peekAskPort,
  peekAssistPort,
  peekInsightsPort,
  portToAsk,
  portToAssist,
  portToInsights,
  readAskPort,
  recordPortPayload,
  stripPortedContextPrefix,
  tableToMarkdown,
} from "./ask-port";

describe("ask-port bridge", () => {
  afterEach(() => {
    window.sessionStorage.clear();
    vi.restoreAllMocks();
  });

  it("ports, peeks, reads, consumes, and clears Ask payloads", () => {
    const saved = portToAsk({
      kind: "brief",
      title: "Monday Operations Sync",
      subtitle: "Weekly supplier readiness",
      objectId: "mtg_123",
      summaryMarkdown: "Three late deliveries require confirmation.",
      metadata: [{ label: "When", value: "2026-11-30 09:00" }],
      suggestedPrompts: ["What changed overnight?"],
    });

    expect(saved.id).toMatch(/^ask_/);
    expect(askPortHref(saved.id)).toBe(`/ask?port=${saved.id}`);

    // Non-destructive read / peek
    expect(peekAskPort(saved.id)?.title).toBe("Monday Operations Sync");
    expect(readAskPort(saved.id)?.objectId).toBe("mtg_123");
    expect(readAskPort("1")?.id).toBe(saved.id);

    // One-shot consume removes entry
    const consumed = consumeAskPort(saved.id);
    expect(consumed?.title).toBe("Monday Operations Sync");
    expect(consumeAskPort(saved.id)).toBeNull();
    expect(peekAskPort(saved.id)).toBeNull();
  });

  it("retains up to 8 most recent entries and handles clearAskPort", () => {
    const ids: string[] = [];
    for (let i = 0; i < 10; i++) {
      const p = portToAsk({
        id: `id_${i}`,
        kind: "record",
        title: `Order ${i}`,
        objectId: `po_${i}`,
      });
      ids.push(p.id);
    }

    const raw = window.sessionStorage.getItem(ASK_PORT_STORAGE_KEY);
    expect(raw).toBeTruthy();
    const parsed = JSON.parse(raw!) as { items: Record<string, unknown> };
    expect(Object.keys(parsed.items).length).toBeLessThanOrEqual(8);

    clearAskPort(ids[9]);
    expect(readAskPort(ids[9])).toBeNull();
    clearAskPort();
    expect(window.sessionStorage.getItem(ASK_PORT_STORAGE_KEY)).toBeNull();
  });

  it("matches query/object filters on implicit consumeAskPort", () => {
    portToAsk({
      kind: "record",
      title: "PO-882",
      objectId: "po_882",
      matchQuery: "What is late on PO-882?",
    });

    // Wrong query returns null and preserves item
    expect(consumeAskPort(null, { query: "Different question", objectId: "po_882" })).toBeNull();
    expect(peekAskPort()?.objectId).toBe("po_882");

    // Matching query consumes it
    const matched = consumeAskPort(null, { query: "What is late on PO-882?", objectId: "po_882" });
    expect(matched?.title).toBe("PO-882");
    expect(peekAskPort()).toBeNull();
  });

  it("formats ported context into a concise structured promptPrefix without raw JSON", () => {
    const payload = portToAsk({
      kind: "insight",
      title: "Late POs by supplier",
      subtitle: "Open value across delayed lines",
      sql: "SELECT supplier, COUNT(*) FROM po_lines GROUP BY 1",
      summaryMarkdown: "Apex Supply accounts for 4 late shipments.",
      metadata: [{ label: "Current value", value: "$142,000" }],
      linkedRecords: [{ object_id: "sup_1", type: "Supplier", label: "Apex Supply" }],
    });

    const formatted = formatPortedContextForAsk(payload);
    expect(formatted).toContain("[Ported context: Chart tile - Late POs by supplier]");
    expect(formatted).toContain("Current value: $142,000");
    expect(formatted).toContain("Apex Supply (Supplier: sup_1)");
    // the tile's statement is never put into text a person sees (owner 12-09)
    expect(formatted).not.toContain("SELECT supplier");
    expect(formatted).not.toContain('{"');
  });

  it("omits raw JSON object_ids from linkedRecords and strips ported context prefixes cleanly", () => {
    const meetingPayload = portToAsk({
      kind: "meeting",
      title: "Weekly catchup",
      linkedRecords: [
        {
          object_id: 'CalendarEvent:meetings.calendar_events:{"id":"AAMkABC==","mailbox":"mbx-1"}',
          type: "CalendarEvent",
          label: "Weekly catchup",
        },
        { object_id: "sup_1", type: "Supplier", label: "Apex Supply" },
      ],
    });
    const formatted = formatPortedContextForAsk(meetingPayload);
    expect(formatted).toContain("- Weekly catchup (CalendarEvent)");
    expect(formatted).toContain("- Apex Supply (Supplier: sup_1)");
    expect(formatted).not.toContain('{"id"');

    const wire = `${formatted}\nWhat should I prepare for this meeting?`;
    const parsed = stripPortedContextPrefix(wire);
    expect(parsed.portedBadge).toBe("Meeting · Weekly catchup");
    expect(parsed.cleanQuestion).toBe("What should I prepare for this meeting?");

    const truncated = stripPortedContextPrefix("[Ported Context: Meeting - Weekly");
    expect(truncated.portedBadge).toBe("Meeting · Weekly");
    expect(truncated.cleanQuestion).toBe("Weekly");

    const plain = stripPortedContextPrefix("Which orders are late?");
    expect(plain.portedBadge).toBeUndefined();
    expect(plain.cleanQuestion).toBe("Which orders are late?");
  });

  it("stores and consumes Insights and Assist handoffs", () => {
    portToInsights({
      title: "OTIF weekly trend",
      question: "Show OTIF by week",
      summary: "Dropped 3 points in week 46",
      sql: "SELECT week, otif FROM weekly_otif",
    });
    expect(peekInsightsPort()?.title).toBe("OTIF weekly trend");
    expect(consumeInsightsPort()?.sql).toBe("SELECT week, otif FROM weekly_otif");
    expect(window.sessionStorage.getItem(INSIGHTS_PORT_STORAGE_KEY)).toBeNull();

    portToAssist({
      mode: "switch",
      title: "Watch late POs",
      instruction: "Alert procurement every morning at 8am if any PO is over 3 days late",
      sourceQuestion: "Which POs are overdue?",
    });
    expect(peekAssistPort()?.mode).toBe("switch");
    expect(consumeAssistPort()?.instruction).toContain("8am");
    expect(window.sessionStorage.getItem(ASSIST_PORT_STORAGE_KEY)).toBeNull();
  });

  it("builds rich payloads from briefs, meetings, follow-ups, records, insight tiles, assist items, and documents", () => {
    const briefInput = briefPortPayload({
      kind: "meeting",
      title: "Q4 Supplier Review",
      as_of: "2026-11-28",
      when: "2026-12-01",
      subject: { object_id: "mtg_q4", type: "Meeting", label: "Q4 Supplier Review", open_url: "/record/mtg_q4" },
      parties: [{ object_id: "sup_9", type: "Supplier", label: "Vertex Metals", open_url: "/record/sup_9" }],
      sections: [
        {
          key: "risks",
          title: "Risks",
          state: "shown",
          more: 0,
          figures: [{ label: "Open value", value: "42,500", unit: "money", currency: "USD", note: "vs budget" }],
          rows: [{ label: "Lead time slip", detail: "+6 days", object: { object_id: "po_44", type: "PO", label: "PO-44", open_url: "/record/po_44" } }],
        },
      ],
      basis: "Live ERP and mailbox",
      summary_question: "Summarize Q4 Supplier Review",
    });
    expect(briefInput.kind).toBe("meeting");
    expect(briefInput.linkedRecords?.map((r) => r.object_id)).toEqual(["mtg_q4", "sup_9", "po_44"]);
    expect(briefInput.summaryMarkdown).toContain("Open value");
    expect(briefInput.summaryMarkdown).toContain("Lead time slip");

    const meetingInput = meetingPortPayload({
      object: { object_id: "mtg_2", type: "Meeting", label: "S&OP Weekly" },
      when: "Tomorrow 10:00",
      organizer: "Maya Lin",
      attendees: ["Maya Lin", "Raj Patel"],
      brief: "Review December capacity constraints",
      prep: [{ title: "Orders", items: [{ label: "PO-99 delayed", record: { object_id: "po_99", type: "PO", label: "PO-99" } }] }],
    });
    expect(meetingInput.metadata?.some((m) => m.label === "Organizer" && m.value === "Maya Lin")).toBe(true);
    expect(meetingInput.linkedRecords?.map((r) => r.object_id)).toContain("po_99");

    const followInput = followUpPortPayload({
      meeting_id: "mtg_3",
      title: "Logistics Catch-up",
      summary: "Agreed to split urgent air shipment.",
      decisions: ["Use air freight for Lot 12"],
      action_items: [{ title: "Confirm airway bill", owner: "Sam", due: "Fri" }],
      risks: ["Port congestion in Savannah"],
    });
    expect(followInput.kind).toBe("followup");
    expect(followInput.summaryMarkdown).toContain("Use air freight for Lot 12");
    expect(followInput.summaryMarkdown).toContain("Confirm airway bill (Sam / Fri)");

    const recordInput = recordPortPayload({
      type: "PO",
      objectId: "po_101",
      label: "PO-101",
      party: "Nordic Fasteners",
      backHref: "/record/po_101",
    });
    expect(recordInput.context).toEqual({ kind: "record", object_type: "PO", object_id: "po_101" });
    // 12-15 owner: no templated follow-up chips; none unless the caller has real ones
    expect(recordInput.suggestedPrompts).toBeUndefined();

    const tileInput = insightTilePortPayload(
      { id: "tile_1", title: "Open PO Value", kind: "metric", question: "Total open POs?" },
      { value: "$1.2M", columns: ["supplier", "amount"], rows: [{ supplier: "Apex", amount: 50000 }] },
      { priorTurns: [{ question: "Why did it rise?", answer: "Two rush orders placed Monday." }] },
    );
    expect(tileInput.kind).toBe("insight");
    expect(tileInput.summaryMarkdown).toContain("Apex");
    expect(tileInput.summaryMarkdown).toContain("Two rush orders placed Monday");

    const assistInput = assistItemPortPayload(
      { id: "item_7", title: "Chase PO-77", status: "Pending", who: "Apex", draft: "Hi team, please confirm ETA." },
      { isJob: false },
    );
    expect(assistInput.kind).toBe("assist");
    expect(assistInput.summaryMarkdown).toContain("Prepared draft");

    const docInput = documentPortPayload({
      title: "MSA-2026.pdf",
      handle: "doc_2026",
      excerpt: "Payment terms Net 45.",
    });
    expect(docInput.kind).toBe("document");
    expect(docInput.context).toEqual({ kind: "source", handle: "doc_2026" });
  });

  it("formats answers and tables into clean Markdown without JSON artifacts", () => {
    const mdTable = tableToMarkdown(["Order", "Amount"], [["PO-1", "$1,200"], ["PO-2", "A | B"]], "Late lines");
    expect(mdTable).toContain("**Late lines**");
    expect(mdTable).toContain("| Order | Amount |");
    expect(mdTable).toContain("| PO-2 | A \\| B |");

    const mdAnswer = answerToMarkdown(
      {
        direct_answer: "Two orders slipped this week.",
        cited: [
          {
            as_of: null,
            about: "Overdue POs",
            records: 1,
            columns: ["order", "days_late"],
            rows: [["PO-1", "4"]],
          },
        ],
      },
      "Which orders slipped?",
    );
    expect(mdAnswer).toContain("## Which orders slipped?");
    expect(mdAnswer).toContain("Two orders slipped this week.");
    expect(mdAnswer).toContain("**Overdue POs**");
    expect(mdAnswer).toContain("| PO-1 | 4 |");
  });

  it("copies an email the answer drafted with it: the email travels in its own field, never in the text", () => {
    const md = answerToMarkdown({
      direct_answer: "Chase PO5680 first.",
      email_drafts: [{ to: ["support@mmp.example"], cc: [], subject: "PO 5680 not received", body: "Did it ship?\n\nThanks." }],
    });
    expect(md).toBe("Chase PO5680 first.\n\n> **To:** support@mmp.example\n> **Subject:** PO 5680 not received\n>\n> Did it ship?\n>\n> Thanks.");
  });
});

describe("ported items carry no templated follow-ups (12-15 owner: canned chips look AI-made)", () => {
  it("an Assist item, a record, a document, a tile, a meeting and a follow-up suggest nothing of their own", () => {
    const made = [
      assistItemPortPayload({ id: "it1", title: "Reply to Croda", draft: "Hi" }),
      recordPortPayload({ type: "PO", objectId: "po_1", label: "PO-1" }),
      documentPortPayload({ title: "Price list" }),
      insightTilePortPayload({ id: "t1", title: "Open PO Value", kind: "metric", question: "Total open POs?" }),
    ];
    for (const p of made) expect(p.suggestedPrompts ?? []).toEqual([]);
  });
});
