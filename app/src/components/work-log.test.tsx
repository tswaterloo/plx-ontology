import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { WorkLogEvent } from "@/lib/types";
import { cleanWorkTitle, continueHref, recordName, WorkLogRow } from "./work-log";

const api = vi.hoisted(() => ({ organiseWorkThread: vi.fn() }));
vi.mock("@/lib/api", async (original) => ({ ...(await original<object>()), ...api }));

const sent = (over: Partial<WorkLogEvent> = {}): WorkLogEvent => ({
  seq: 7, at: "2026-11-10T15:00:00Z", mine: true, kind: "action", verb: "sent", title: "PO 90412 ship date",
  thread: "card:card-1", source: "actions_journal", records: [], people: ["buyer@vendor.example"], pinned: false,
  loop: { state: "overdue", nudge: "No reply from buyer@vendor.example in 3 days.", follow_up: "Draft a short follow-up" }, ...over,
});

describe("work log", () => {
  it("continues each kind of thread where it lives", () => {
    expect(continueHref("ask:abc123")).toBe("/ask?c=abc123");
    expect(continueHref("autopilot:it-9")).toBe("/assist?item=it-9");
    expect(continueHref("record:PurchaseOrder/PO-90412")).toContain("PO-90412");
    expect(continueHref("record:saved/question")).toBe("/work-log");
    // a note left on a general page continues on that page (WEB-035), as the server's resume says
    expect(continueHref("record:page/team")).toBe("/team");
    expect(continueHref("record:page/late")).toBe("/late");
    expect(continueHref("record:page/meetings")).toBe("/meetings");
    expect(continueHref("record:page/ask/history")).toBe("/ask/history");
    // never a path that leaves the app or climbs out of it
    expect(continueHref("record:page//evil.example/x")).toBe("/evil.example/x"); // still a path in this app, never a host
    for (const bad of ["record:page/..%2F..", "record:page/../../etc", "record:page/a b", "record:page/http://x", "record:page/"])
      expect(continueHref(bad)).toBe("/work-log");
  });

  it("an overdue send nudges, drafts the follow-up in Ask and can be closed by its person", async () => {
    api.organiseWorkThread.mockResolvedValue({});
    const changed = vi.fn();
    render(<ul><WorkLogRow e={sent()} onChanged={changed} /></ul>);
    expect(screen.getByText(/No reply from buyer@vendor.example/)).toBeTruthy();
    expect(screen.getByRole("link", { name: "Draft a follow-up" }).getAttribute("href")).toBe("/ask?q=Draft%20a%20short%20follow-up");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(api.organiseWorkThread).toHaveBeenCalledWith("card:card-1", { closed: true }));
    expect(changed).toHaveBeenCalled();
  });

  it("a dry-run send reads as prepared, never as sent", () => {
    render(<ul><WorkLogRow e={sent({ verb: "prepared", loop: null })} /></ul>);
    const row = screen.getByTestId("work-log-row");
    expect(row).toHaveTextContent("Prepared (not sent): PO 90412 ship date");
    expect(row).not.toHaveTextContent(/\bSent\b|Sent and done/);
    expect(row).toHaveTextContent("Not sent");
  });

  it("a draft with no subject is never named \"Draft email\"", () => {
    render(<ul><WorkLogRow e={sent({ verb: "prepared", loop: null, thread_name: "Draft email", title: "Draft email" } as Partial<WorkLogEvent>)} /></ul>);
    expect(screen.getByTestId("work-log-row")).not.toHaveTextContent("Draft email");
  });

  it("someone else's line (the owner's view) offers no continue, pin or close", () => {
    render(<ul><WorkLogRow e={sent({ mine: false, reader_name: "Ana" })} showWho /></ul>);
    expect(screen.getByText("Ana")).toBeTruthy();
    expect(screen.queryByRole("link", { name: "Continue" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
  });

  it("names a record the log kept without a label by its number or kind, never its key", () => {
    render(<WorkLogRow e={sent({ kind: "autopilot", verb: "prepared", loop: null, records: [{ object_id: "PurchaseOrder:demo:90455", type: "PurchaseOrder" }] } as Partial<WorkLogEvent>)} />);
    const row = screen.getByTestId("work-log-row");
    expect(row).toHaveTextContent("PO 90455");
    expect(row).toHaveTextContent("Assist");
    expect(row).not.toHaveTextContent("PurchaseOrder:demo");
    expect(recordName({ object_id: 'PurchaseOrder:bc.purchase_orders:{"no":"1"}', type: "PurchaseOrder" })).toBe("Purchase order");
    expect(recordName({ object_id: "SalesOrder:demo:77120", type: "SalesOrder", label: "SO 77120 Glow" })).toBe("SO 77120 Glow");
  });

  it("cleans dangling 'at.' and 'at,' fragments left when trailing git SHAs are stripped without harming normal 'at' phrases", () => {
    expect(
      cleanWorkTitle("TASK-2999: Merge gate for portal #4123 (TASK-2999 slice 2, QC stock move on release/reject) at head 9a4f3c21b0. Money class."),
    ).toEqual({
      code: "TASK-2999",
      title: "Merge gate for portal #4123 (TASK-2999 slice 2, QC stock move on release/reject). Money class.",
    });

    expect(
      cleanWorkTitle("Approve the merge of PR #4134 (TASK-6143, Production Costing S5) at, requested by vince@petrasoap.com."),
    ).toEqual({
      code: null,
      title: "Approve the merge of PR #4134 (TASK-6143, Production Costing S5), requested by vince@petrasoap.com.",
    });

    expect(
      cleanWorkTitle("Vince asks you to approve the merge of PR #4127 (TASK-6125 costing S2, a money-class change) at. I prepared the approval for your confirmation."),
    ).toEqual({
      code: null,
      title: "Vince asks you to approve the merge of PR #4127 (TASK-6125 costing S2, a money-class change). I prepared the approval for your confirmation.",
    });

    // Normal English "at" phrases remain untouched
    expect(cleanWorkTitle("Meeting at 8:00 AM with Vince")).toEqual({
      code: null,
      title: "Meeting at 8:00 AM with Vince",
    });
  });
});
