import { render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { checkedLine } from "@/lib/checked";
import { applyEvent } from "@/lib/thread";
import type { Answer } from "@/lib/types";
import { AnswerCard, type Turn } from "./answer-card";

const answer = (checked: Answer["checked"], text = "November revenue was 1,070,000.00 CAD."): Answer =>
  ({
    answer_id: "a1",
    question: "revenue in November?",
    conversation_id: "c1",
    outcome: "answered",
    latency_ms: 10,
    access_label: null,
    direct_answer: text,
    facts: [],
    not_found: [],
    hidden: { count: 0, by_owner: [] },
    conflicts: [],
    freshness: { as_of: "2026-12-08T12:00:00Z" },
    cited: [],
    checked,
  }) as Answer;

describe("quick, then checked", () => {
  it("the answer shows at once while it is checked; the checking reads never hide it", async () => {
    let turn: Turn = { id: "t", question: "q", phase: "thinking", streamed: "" };
    turn = applyEvent(turn, { event: "token", data: { text: "November revenue was 818,000.00 CAD.", whole: true, checking: "Sage GL sales" } });
    turn = applyEvent(turn, { event: "status", data: { step: "reading", message: "Querying the general ledger", elapsed_ms: 1 } });
    expect(turn).toMatchObject({ phase: "streaming", checking: "Sage GL sales", streamed: "November revenue was 818,000.00 CAD." });
    render(<AnswerCard turn={turn} />);
    await waitFor(() => expect(screen.getByTestId("simple-answer")).toHaveTextContent("November revenue was 818,000.00 CAD."));
    expect(screen.getByTestId("answer-checked")).toHaveTextContent("Checking against Sage GL sales");
  });

  it("the finished answer says how its check ended, a correction with why and the answer shown first", () => {
    let turn: Turn = { id: "t", question: "q", phase: "streaming", streamed: "x", checking: "Sage GL sales", simple: true };
    turn = applyEvent(turn, {
      event: "answer",
      data: answer({ state: "corrected", against: "Sage GL sales", why: "the invoices net credit notes the GL never posted", before: "November revenue was 818,000.00 CAD." }),
    });
    expect(turn.checking).toBeUndefined();
    render(<AnswerCard turn={turn} />);
    const line = screen.getByTestId("answer-checked");
    expect(line).toHaveTextContent("Corrected after checking against Sage GL sales: the invoices net credit notes the GL never posted.");
    expect(line).toHaveTextContent("The answer shown first");
  });

  it("each way a check ends reads as one plain line; none started reads as nothing", () => {
    expect(checkedLine({ state: "checked", against: "Sage GL sales" })).toBe("Checked against Sage GL sales.");
    expect(checkedLine({ state: "doubted", against: "the GL", why: "off by 25%." })).toBe("Checking against the GL found a problem: off by 25%.");
    expect(checkedLine({ state: "unfinished", against: "the GL" })).toBe("Not checked: the check against the GL did not finish.");
    expect(checkedLine(null)).toBeNull();
    expect(checkedLine(undefined, "  ")).toBeNull();
  });
});
