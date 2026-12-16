import { describe, expect, it } from "vitest";
import type { Turn } from "@/components/answer-card";
import { applyEvent, conversationOf, endedTurn, historyOf, RUN_INTERRUPTED_ERROR, runStart, STOPPED_ERROR } from "./thread";
import type { Answer } from "./types";

const answer: Answer = {
  answer_id: "a1",
  question: "why late",
  conversation_id: "conv_1",
  outcome: "answered",
  latency_ms: 10,
  access_label: null,
  direct_answer: "PO 5280 is late.",
  facts: [],
  not_found: [],
  hidden: { count: 0, by_owner: [] },
  conflicts: [],
  freshness: { as_of: "2026-10-29T10:00:00Z" },
};
const base: Turn = { id: "t", question: "why late", phase: "thinking", streamed: "" };

describe("applyEvent", () => {
  // 12-15 owner: "the timer keeps resetting"; the list kept only the last 8 steps
  it("keeps every step of a long run, and a reattach sent the steps again places each once", () => {
    for (const n of [1, 10, 60]) {
      let t = base;
      const said = (i: number) => `Searching mail ${i}`;
      for (let i = 1; i <= n; i++) t = applyEvent(t, { event: "status", data: { step: "reading", message: said(i), elapsed_ms: i, ordinal: i } });
      const all = Array.from({ length: n }, (_, i) => said(i + 1));
      expect(t.steps).toEqual(all);
      // the stream drops; the reattach replays every status frame, then the run goes on
      for (let i = 1; i <= n; i++) t = applyEvent(t, { event: "status", data: { step: "reading", message: said(i), elapsed_ms: i, ordinal: i } });
      expect(t.steps).toEqual(all);
      t = applyEvent(t, { event: "status", data: { step: "reading", message: "Reading Teams", elapsed_ms: 1, ordinal: n + 1 } });
      expect(t.steps).toEqual([...all, "Reading Teams"]);
    }
  });

  it("times the run from the server's start: a reconnect or reload never moves it later", () => {
    const sent = 1_000_000;
    let t: Turn = { ...base, startedMs: sent };
    // the POST answers 300 ms after sending, the run 0 ms old: the earlier start stays
    t = applyEvent(t, { event: "run", data: { elapsed_ms: 0, received_ms: sent + 300 } });
    expect(t.startedMs).toBe(sent);
    // a reattach 93 s in whose response was slow to arrive: still never later
    t = applyEvent(t, { event: "run", data: { elapsed_ms: 93_000, received_ms: sent + 93_900 } });
    expect(t.startedMs).toBe(sent);
    // a reloaded page knows no start until its stream says; then it is the run's own
    const reopened = applyEvent({ ...base }, { event: "run", data: { elapsed_ms: 49_000, received_ms: sent + 60_000 } });
    expect(reopened.startedMs).toBe(sent + 11_000);
    expect(runStart(undefined, { elapsed_ms: Number.NaN, received_ms: 5 })).toBeUndefined();
  });

  it("keeps each progress step once, in order, and the verdict before the words", () => {
    let t = base;
    for (const message of ["Reading your question", "Finding PO 90412", "Finding PO 90412", "Reading Business Central receipts"])
      t = applyEvent(t, { event: "status", data: { step: "reading", message, elapsed_ms: 1 } });
    expect(t.steps).toEqual(["Reading your question", "Finding PO 90412", "Reading Business Central receipts"]);
    t = applyEvent(t, { event: "verdict", data: { text: "PO 90412 is 12 days late." } });
    expect(t).toMatchObject({ phase: "thinking", verdict: "PO 90412 is 12 days late." });
    t = applyEvent(t, { event: "answer", data: answer });
    expect(t).toMatchObject({ phase: "done", answer });
  });

  it("streams tokens, then replaces them with the final answer", () => {
    let t = applyEvent(base, { event: "token", data: { text: "PO " } });
    t = applyEvent(t, { event: "token", data: { text: "5280" } });
    expect(t).toMatchObject({ phase: "streaming", streamed: "PO 5280" });
    t = applyEvent(t, { event: "answer", data: answer });
    expect(t).toMatchObject({ phase: "done", answer });
  });

  it("shows a plain sentence for a stream error, never the payload", () => {
    const t = applyEvent(base, { event: "error", data: { code: "boom", message: "psycopg.OperationalError" } });
    const internal = applyEvent(base, { event: "error", data: { code: "internal", message: "Something went wrong; quote incident 9f3a01bc." } });
    expect(internal.error).toContain("incident 9f3a01bc");
    const busy = applyEvent(base, { event: "error", data: { code: "busy", message: "x" } });
    expect(busy).toMatchObject({ phase: "error", notice: "busy" });
    expect(applyEvent(base, { event: "error", data: { code: "ask_not_served", message: "x" } }).notice).toBe("off");
    expect(t.notice).toBeUndefined();
    expect(t.phase).toBe("error");
    expect(t.error).not.toContain("psycopg");
  });
});

describe("historyOf", () => {
  it("sends prior questions and finished answers so follow-ups keep context", () => {
    const turns: Turn[] = [
      { ...base, id: "1", phase: "done", answer },
      { ...base, id: "2", question: "and the other one?", phase: "error", error: "x" },
    ];
    expect(historyOf(turns)).toEqual([
      { role: "user", text: "why late" },
      { role: "assistant", text: "PO 5280 is late." },
      { role: "user", text: "and the other one?" },
    ]);
    expect(conversationOf(turns)).toBe("conv_1");
  });

  it("carries the whole conversation: every turn, every character", () => {
    const many = Array.from({ length: 300 }, (_, i) => ({ ...base, id: String(i), question: `q${i}`, phase: "done" as const, answer }));
    const h = historyOf(many);
    expect(h).toHaveLength(600);
    expect(h[0]).toEqual({ role: "user", text: "q0" });
    expect(historyOf([{ ...base, question: "x".repeat(200000) }])[0].text).toHaveLength(200000);
  });

  it("ignores a malformed conversation id", () => {
    expect(conversationOf([{ ...base, phase: "done", answer: { ...answer, conversation_id: "../../x y" } }])).toBeUndefined();
  });
});

// 12-15: a chat stopped before its first answer said "couldn't be opened" on reload
describe("endedTurn", () => {
  it("reopens a turn as it ended: stopped with its steps and files, cut by a restart, failed with its words", () => {
    const doc = { name: "customers.xlsx", kind: "xlsx", size: 2048, download_url: "/api/x" };
    const stopped = endedTurn("top 3 customers", { reason: "stopped", steps: ["Reading orders"], documents: [doc] });
    expect([stopped.phase, stopped.error, stopped.stopped, stopped.steps, stopped.liveDocuments]).toEqual(["error", STOPPED_ERROR, true, ["Reading orders"], [doc]]);
    const cut = endedTurn("q", { reason: "restart", steps: [], documents: [] });
    expect([cut.error, cut.retryLabel, cut.stopped]).toEqual([RUN_INTERRUPTED_ERROR, "Resend", undefined]);
    const failed = endedTurn("q", { reason: "error", message: "Something went wrong (incident abc).", steps: [], documents: [] });
    expect([failed.error, failed.stopped]).toEqual(["Something went wrong (incident abc).", undefined]);
    // no words kept (an older row): still says it did not finish, never a blank turn
    expect(endedTurn("q", { reason: "stalled", steps: [], documents: [] }).error).toMatch(/didn't finish/);
  });
});
