import { act, cleanup, renderHook } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { AssistJob, PreparedItem } from "@/lib/api";
import type { ProactiveSuggestion } from "@/lib/types";

const mocks = vi.hoisted(() => ({
  decideAutopilotItem: vi.fn(),
  decideAssistPiece: vi.fn(),
  prepareAssistChange: vi.fn(),
  getPrepared: vi.fn(),
  preparedStep: vi.fn(),
  invalidateAssistCaches: vi.fn(),
}));

vi.mock("@/lib/api", async (orig) => ({
  ...(await orig<typeof import("@/lib/api")>()),
  decideAutopilotItem: (...a: unknown[]) => mocks.decideAutopilotItem(...a),
  decideAssistPiece: (...a: unknown[]) => mocks.decideAssistPiece(...a),
  prepareAssistChange: (...a: unknown[]) => mocks.prepareAssistChange(...a),
  getPrepared: (...a: unknown[]) => mocks.getPrepared(...a),
  preparedStep: (...a: unknown[]) => mocks.preparedStep(...a),
  invalidateAssistCaches: (...a: unknown[]) => mocks.invalidateAssistCaches(...a),
}));

import { dedupeAssistQueues, jobTitle } from "./data";
import { tomorrowMorningIso, useItem } from "./run";

function sampleItem(overrides: Partial<PreparedItem> = {}): PreparedItem {
  return {
    item_id: "item-1",
    sender: "jordan@supplier.example",
    channel: "mail",
    subject: "PO100109 delivery update",
    message: "Can you confirm receipt?",
    kind: "reply",
    to: ["jordan@supplier.example"],
    cc: [],
    body: "Yes, confirmed.",
    edited: false,
    ask: "Confirm delivery update",
    facts: [],
    created_at: "2026-12-01T09:00:00Z",
    ...overrides,
  };
}

function sampleJob(overrides: Partial<AssistJob> = {}): AssistJob {
  return {
    job_id: "job-100",
    text: "Chase PO100109 with Jordan",
    status: "finished",
    reason: "",
    message: "",
    progress: "",
    requested_at: "2026-12-01T10:00:00Z",
    summary: "",
    checklist: [],
    found: "",
    not_found: "",
    nothing: "",
    planned: 1,
    unread: [],
    fallbacks: [],
    plan_reads: [],
    unread_reads: [],
    pieces: [
      {
        n: 1,
        title: "Email Jordan on PO100109",
        instruction: "Email Jordan",
        status: "prepared",
        why: "",
        message: "",
        summary: "",
        reply: "Hi Jordan",
        ask: null,
        proposals: [],
        todos: [],
        note: "",
        warning: "",
        nothing: "",
        held_back: [],
        reads: [],
        tool_reads: [],
        reads_traced: false,
        records_unread: [],
        unread_reads: [],
        planned_records: [],
        decision: "",
        edited_text: "",
        prepared_ids: {},
      },
    ],
    ...overrides,
  };
}

describe("Assist core helpers: snooze payload, clean jobTitle, and queue deduplication", () => {
  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("always sends a valid ISO `until` timestamp when snoozing an item via useItem.later()", async () => {
    mocks.decideAutopilotItem.mockResolvedValue({ item_id: "item-1" });
    const onStep = vi.fn();
    const onGone = vi.fn();
    const item = sampleItem();

    const { result } = renderHook(() => useItem(item, onStep, onGone));

    await act(async () => {
      await result.current.later();
    });

    expect(mocks.decideAutopilotItem).toHaveBeenCalledTimes(1);
    const [calledId, payload] = mocks.decideAutopilotItem.mock.calls[0];
    expect(calledId).toBe("item-1");
    expect(payload.decision).toBe("snooze");
    expect(typeof payload.until).toBe("string");
    expect(Number.isNaN(Date.parse(payload.until))).toBe(false);
    expect(new Date(payload.until).getTime()).toBeGreaterThan(Date.now());
    expect(onGone).toHaveBeenCalledWith("item-1", "Moved to tomorrow", {
      decision: "snooze",
      until: payload.until,
    });
  });

  it("tomorrowMorningIso returns 8:00 AM tomorrow as a valid ISO string", () => {
    const iso = tomorrowMorningIso(new Date("2026-12-01T14:30:00"));
    const dt = new Date(iso);
    expect(dt.getHours()).toBe(8);
    expect(dt.getMinutes()).toBe(0);
    expect(dt.getDate()).toBe(2);
  });

  it("strips internal bracketed prompt instructions from jobTitle()", () => {
    const raw =
      "Chase PO100109 with Jordan.\n\n[Systems scope: Mail, BC. Tone: brief and direct (2-3 lines). Prepare all required cross-system writes and drafts ready for approval, and read any linked web pages if relevant.]";
    expect(jobTitle(raw)).toBe("Chase PO100109 with Jordan.");
    expect(jobTitle("Review AO-26334E [Prepare all required cross-system writes and drafts ready for approval]")).toBe(
      "Review AO-26334E",
    );
  });

  it("deduplicates matching matters across Assist jobs, PreparedItems, and Proactive Suggestions", () => {
    const job = sampleJob();
    const duplicateReply = sampleItem({ item_id: "dup-po", subject: "Re: PO100109 status" });
    const uniqueReadyReply = sampleItem({
      item_id: "ready-2",
      subject: "Confirm AO-26334E spec sheet",
      body: "Attached is the updated spec sheet.",
    });
    const uniqueTodo = sampleItem({
      item_id: "todo-1",
      kind: "todo",
      subject: "Review quarterly pricing sheet",
      body: "",
    });
    const dupSuggestion = {
      id: "sug-dup",
      headline: "PO100109 is 5 days late",
      subject: { type: "PurchaseOrder", object_id: "PurchaseOrder:bc:PO100109", label: "PO100109", open_url: "/po/PO100109" },
      draft: {
        audience: "vendor",
        channel: "email",
        subject: "PO100109 ETA",
        body: "Hi Jordan",
        to: { name: "Jordan", address: "jordan@supplier.example" },
        sent: false,
        status: "draft_not_sent",
      },
      reasoning: [],
      missing: [],
      actions: [],
    } as unknown as ProactiveSuggestion;
    const uniqueSuggestion = {
      id: "sug-unique",
      headline: "PO-346 is 7 days late",
      subject: { type: "PurchaseOrder", object_id: "PurchaseOrder:bc:PO-346", label: "PO-346", open_url: "/po/PO-346" },
      draft: {
        audience: "vendor",
        channel: "email",
        subject: "PO-346 ETA",
        body: "Hi Sam",
        to: { name: "Sam", address: "sam@vendor.example" },
        sent: false,
        status: "draft_not_sent",
      },
      reasoning: [],
      missing: [],
      actions: [],
    } as unknown as ProactiveSuggestion;

    const q = dedupeAssistQueues({
      jobs: [job],
      items: [duplicateReply, uniqueReadyReply, uniqueTodo],
      suggestions: [dupSuggestion, uniqueSuggestion],
    });

    expect(q.readyJobs.map((j) => j.job_id)).toEqual(["job-100"]);
    // Duplicate PO100109 item and suggestion are suppressed
    // Needs you is one list: the undrafted to-do sits beside the drafted reply (walk 12-02)
    expect(q.readyItems.map((i) => i.item_id)).toEqual(["ready-2", "todo-1"]);
    expect(q.readySuggestions.map((s) => s.id)).toEqual(["sug-unique"]);
    expect(q.waitingItems).toEqual([]);
  });
  it("shows a job started from a card on that card's row, never as a second Needs-you row", () => {
    const card = sampleItem({ item_id: "matter-1", ask: "Choose the key model", subject: "Key model", body: "" });
    const other = sampleItem({ item_id: "matter-2", ask: "Renew the Portal key", subject: "Portal key", body: "" });
    const ready = sampleJob({ job_id: "job-a", text: "Do it: Choose the key model", from_item: "matter-1" });
    const unrelated = sampleJob({ job_id: "job-b", text: "Look at open invoices", from_item: null });
    const q = dedupeAssistQueues({ jobs: [ready, unrelated], items: [card, other] });
    // the card stays (its words match the job's, but the job names it); the job is not a second row
    expect(q.readyItems.map((i) => i.item_id)).toEqual(["matter-1", "matter-2"]);
    expect(q.readyJobs.map((j) => j.job_id)).toEqual(["job-b"]);
    expect(q.jobByItem.get("matter-1")?.job_id).toBe("job-a");
    expect(q.jobByItem.has("matter-2")).toBe(false);
    // a job that names a card that is not listed has no card to ride on: it keeps its own row
    const orphan = sampleJob({ job_id: "job-c", from_item: "gone" });
    expect(dedupeAssistQueues({ jobs: [orphan], items: [card] }).readyJobs.map((j) => j.job_id)).toEqual(["job-c"]);
  });
});
