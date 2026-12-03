import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { AssistJob, AssistPiece, PreparedItem, QuoteView } from "@/lib/api";
import type { ProjectItem } from "@/lib/projects-api";
import { buildMoved, dayWords, itemFollowUps, itemNoticed, leadSentence, pieceFollowUps, quoteGroups, sentence, topDecision } from "./model";
import { driveLines, plural } from "./drive";
import { ledgerOrder, progressWords } from "./ledger";

const item = (over: Partial<PreparedItem> = {}): PreparedItem => ({
  item_id: "ap_1", sender: "Ricardo Savelli Fuzito", channel: "teams", subject: "", message: "", kind: "reply",
  to: [], cc: [], body: "", edited: false, ask: "", facts: [], created_at: "2026-11-26T15:00:00Z", ...over,
});

const piece = (over: Partial<AssistPiece> = {}): AssistPiece => ({
  n: 1, title: "Your call", instruction: "", status: "prepared", why: "", message: "", summary: "", reply: "", ask: null,
  proposals: [], todos: [], note: "", warning: "", nothing: "", held_back: [], reads: [], tool_reads: [], reads_traced: false,
  records_unread: [], unread_reads: [], planned_records: [], decision: "", edited_text: "", prepared_ids: {}, ...over,
});

const job = (over: Partial<AssistJob> = {}): AssistJob => ({
  job_id: "j1", text: "Decide the key model", status: "finished", reason: "", message: "", progress: "",
  requested_at: "2026-12-01T17:00:00Z", summary: "Ricardo's two decisions are still open. More detail follows.", checklist: [],
  found: "", not_found: "", nothing: "", planned: 0, unread: [], fallbacks: [], plan_reads: [], unread_reads: [], pieces: [], ...over,
});

const quote = (id: string, customer: string, code: string, pct: string | null, making = true): QuoteView => ({
  status: "ok",
  draft: { id, status: "draft", version: 1, updated_at: "2026-12-02", customer: { name: customer, customer_code: code }, product: { name: `P ${id}` }, assumptions: [], selected: "A", options: [] },
  figures: { currency: "USD", selected: "A", options: [] },
  headline: { quantity: "48", unit: "CSE", price: pct ? "45.00" : null, margin_pct: pct, making_money: pct ? making : null },
});

const project = (over: Partial<ProjectItem>): ProjectItem => ({
  id: "mc:X", title: "X", source: "mc", scope: "company", stage: "active", priority: "normal", pool_status: "claimed", owner: "", collaborators: [],
  ball_in_court: "", ball_mine: false, passed_to_me: false, mine: false, waiting_on: "", progress_pct: null, measure: null, measure_note: "",
  blockers: [], last_activity: null, open_url: null, open_label: "", health: null, value_usd: null, value_cad: null, due_date: null,
  linked_records: [], threads: [], notes: "", workbench_notes: "", handoff_log: [], negotiation: null, comments: [], updated_at: "",
  agent_lease: { status: "none", job_id: null, objective: "", by: "", at: null, progress: "", summary: "", note: "", mine: false, inspect_url: null },
  ...over,
});

describe("work preview: what Assist moved", () => {
  it("leads with the decision, words each row from the server's own fields and never invents a count", () => {
    const decided = job({ pieces: [piece({ ask: { question: "Which?", options: [{ label: "1A and 2A", reply: "Hi" }, { label: "Ask Vince", reply: "" }] } })] });
    const lists = buildMoved({
      readyJobs: [decided],
      readyItems: [item({ item_id: "ap_2", body: "Yes, Vince needs to add you.", message: "Thanks, I got the page.\nRequest Id: 1" })],
      waitingItems: [item({ item_id: "m1", matter_kind: "wait", sender: "Ross", to: ["Gia"], summary: "Waiting for the BOL from Gia." })],
      suggestions: [],
      quotes: [quote("qd_a", "Diversified", "DIVE11", "52.0"), quote("qd_b", "Diversified", "DIVE11", "39.5"), quote("qd_c", "Other Co", "OTH", null)],
    });
    expect(lists.ready.map((m) => m.kind)).toEqual(["decision", "draft", "quote", "quote"]);
    expect(topDecision(lists)?.key).toBe("job:j1");
    expect(lists.ready[0].noticed).toBe("Ricardo's two decisions are still open.");
    expect(lists.ready[0].prepared).toBe("2 choices to pick from.");
    expect(lists.ready[1].noticed).toBe("Ricardo Savelli Fuzito wrote in Teams: “Thanks, I got the page.”");
    expect(lists.ready[1].prepared).toBe("Reply drafted: “Yes, Vince needs to add you.”");
    // one row per customer's set of drafts, margins as the server figured them
    expect(lists.ready[2]).toMatchObject({ key: "quote:qd_a,qd_b", noticed: "Quote for Diversified: 2 products drafted.", prepared: "Priced at 39.5% to 52.0% margin; all make money." });
    expect(lists.ready[3].prepared).toBe("Draft started; no price yet.");
    // a wait names whom it waits on, never the reader who sent it
    expect(lists.waiting[0]).toMatchObject({ who: "Gia", noticed: "Waiting for the BOL from Gia." });
    expect(leadSentence(lists, { you: "you", your: "your" }, 0)).toBe(
      "Assist prepared 4 things for you, one of them a decision, and is tracking 1 answer still awaited from others.");
    expect(leadSentence({ ready: [], waiting: [], noticed: [] }, { you: "Ross Pennino", your: "Ross Pennino's" }, 2)).toBe(
      "Nothing prepared waits on Ross Pennino. Assist is working on 2 jobs.");
  });

  it("a quote that loses money says so, and drafts of different customers never merge", () => {
    const groups = quoteGroups([quote("a", "A Co", "A", "12.0", false), quote("b", "B Co", "B", "30.0"), quote("c", "A Co", "A", "20.0")]);
    expect(groups.map((g) => g.quotes.map((q) => q.draft.id))).toEqual([["a", "c"], ["b"]]);
    const lists = buildMoved({ readyJobs: [], readyItems: [], waitingItems: [], suggestions: [], quotes: groups[0].quotes });
    expect(lists.ready[0].prepared).toBe("Priced at 12.0% to 20.0% margin; 1 loses money.");
  });

  it("words: no ellipsis character, an identifier keeps its case, a bare date is that day", () => {
    expect(sentence("waiting… on Gia")).toBe("Waiting on Gia.");
    expect(sentence("plx-customer-portal#4170 used its rounds")).toBe("plx-customer-portal#4170 used its rounds.");
    expect(sentence("he said “yes.”")).toBe("He said “yes.”");
    expect(dayWords("2026-12-02")).toBe("Dec 2");
    expect(itemNoticed(item({ message: "x".repeat(400) }))).toContain("(more when you open it)");
    expect(itemNoticed(item({ message: "x".repeat(400) }))).not.toContain("…");
  });

  it("follow-ups come from the item's own data, and a part with text but no prepared message is not connected", () => {
    expect(itemFollowUps(item({ body: "Hi" }))).toEqual([{ id: "reply", label: "Send this reply to Ricardo Savelli Fuzito in Teams", path: "wired", system: "teams" }]);
    expect(itemFollowUps(item({ kind: "todo", channel: "system" }))).toEqual([]);
    const changes = itemFollowUps(item({ kind: "todo", jobs: [{ index: 0, tool: "plx.prepare_write", system: "bc", operation: "update", reason: "set the ETA", target: {}, change: {} }] }));
    expect(changes).toEqual([{ id: "job:0", label: "Make this change in Business Central: set the ETA", path: "wired", system: "bc" }]);
    expect(pieceFollowUps(piece(), "teams")).toEqual([]);
    const unsent = pieceFollowUps(piece(), "teams", "Hey Ricardo");
    expect(unsent).toHaveLength(1);
    expect(unsent[0]).toMatchObject({ path: "not_connected", label: "Send this reply in Teams" });
    const mail = pieceFollowUps(piece({ proposals: [{ tool: "plx.prepare_write", arguments: { system: "mail", operation: "send_email", change: { to: ["a@b.co"] } } }] }), null);
    expect(mail).toEqual([{ id: "proposal:0", label: "Send this email to a@b.co", path: "wired", system: "mail" }]);
  });
});

describe("work preview: what you drive and the ledger", () => {
  it("orders the work by the counts it states, and says the company view as such", () => {
    expect(plural("batch")).toBe("batches");
    expect(plural("assembly order")).toBe("assembly orders");
    const insights = { home: { basis: "work", window_days: 91, measures: ["measure_x"], work: [
      { type: "Batch", name: "batch", records: 62, share: 0.33 }, { type: "PurchaseOrder", name: "purchase order", records: 70, share: 0.37 }] },
      items: [{ id: "measure_x", title: "X", measure: { id: "x", name: "Late purchase orders" } }] } as never;
    const lines = driveLines({ who: { You: "Jesse Vieira", you: "Jesse Vieira" }, insights, finished: [], waiting: [], projects: null, now: 0 });
    expect(lines.work).toBe("Jesse Vieira works mostly on purchase orders: 70 in the last 91 days, then batches (62).");
    expect(lines.measures).toEqual([{ id: "measure_x", name: "Late purchase orders" }]);
    const company = driveLines({ who: { You: "You", you: "you" }, insights: { home: { basis: "company", window_days: 91, measures: [], work: [] }, items: [] } as never, finished: [], waiting: [], projects: null, now: 0 });
    expect(company.work).toBe("You see the company view: every part of the business is open to you.");
  });

  it("counts only finished jobs of the last 7 days and lists every blocked project of the person", () => {
    const now = Date.parse("2026-12-02T20:00:00Z");
    const jobs = [job({ requested_at: "2026-12-01T00:00:00Z" }), job({ requested_at: "2026-11-01T00:00:00Z" }), job({ status: "stopped", requested_at: "2026-12-01T00:00:00Z" })];
    const blocked = Array.from({ length: 5 }, (_, i) => project({ id: `p${i}`, title: `P${i}`, mine: true, blockers: [{ kind: "overdue", count: 1, oldest_days: 3, label: "1 open task past due" }], measure: { total: 2, done: 1, open: 1, cancelled: 0, unknown_state: 0, progress_pct: 50, overdue: 1, oldest_overdue_days: 3, gates_pending: 0, gated_tasks: 0, closed_7d: 2, opened_7d: null } }));
    const lines = driveLines({ who: { You: "You", you: "you" }, insights: null, finished: jobs, waiting: [], projects: { items: [...blocked, project({ id: "done", stage: "done", mine: true })] } as never, now });
    expect(lines.progress).toBe("Assist finished 1 job this week; 5 open projects with you: 10 tasks closed in the last 7 days, 5 blocked.");
    expect(lines.blockers).toHaveLength(5);
  });

  it("puts the person's own projects first, then what moved last, keeps done rows apart, and says progress in counts", () => {
    const rows = [
      project({ id: "old", stage: "blocked", last_activity: "2025-01-01T00:00:00Z" }),
      project({ id: "new", last_activity: "2026-12-02T00:00:00Z" }),
      project({ id: "mine", mine: true, last_activity: "2026-06-01T00:00:00Z" }),
      project({ id: "ball", ball_mine: true, last_activity: null }),
      project({ id: "fin", stage: "done", last_activity: "2026-12-02T00:00:00Z" }),
    ];
    const { open, done } = ledgerOrder(rows);
    expect(open.map((p) => p.id)).toEqual(["ball", "mine", "new", "old"]);
    expect(done.map((p) => p.id)).toEqual(["fin"]);
    expect(progressWords(project({ measure: { total: 2771, done: 2323, open: 448, cancelled: 429, unknown_state: 0, progress_pct: 84, overdue: 0, oldest_overdue_days: null, gates_pending: 0, gated_tasks: 0, closed_7d: 61, opened_7d: null } }))).toBe("2,323 of 2,771 done (84%)");
    expect(progressWords(project({}))).toBe("No tasks counted");
  });
});

// ---- the page's gate: the server decides, a refused reader sees "not found" ---------------------

const gate = vi.hoisted(() => ({ people: vi.fn() }));
vi.mock("@/lib/api", async (original) => ({ ...(await original<object>()), getViewAsPeople: gate.people }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }), useSearchParams: () => new URLSearchParams(), usePathname: () => "/preview/work" }));
vi.mock("@/components/not-found-body", () => ({ NotFoundBody: () => <p>Page not found</p> }));

describe("work preview page gate", () => {
  it("shows not found when the server refuses the owner-only read, and nothing of the work", async () => {
    const { ApiError } = await import("@/lib/errors");
    gate.people.mockRejectedValueOnce(new ApiError(403, "forbidden"));
    const Page = (await import("@/app/(w)/preview/work/page")).default;
    render(<Page />);
    await waitFor(() => expect(screen.getByText("Page not found")).toBeTruthy());
    expect(screen.queryByTestId("work-preview")).toBeNull();
  });

  it("an unreadable gate is an error with a retry, never the page and never not found", async () => {
    const { ApiError } = await import("@/lib/errors");
    gate.people.mockRejectedValueOnce(new ApiError(502, "bad_gateway"));
    const Page = (await import("@/app/(w)/preview/work/page")).default;
    render(<Page />);
    await waitFor(() => expect(screen.queryByText("Checking your access")).toBeNull());
    expect(screen.queryByText("Page not found")).toBeNull();
    expect(screen.queryByTestId("work-preview")).toBeNull();
  });
});
