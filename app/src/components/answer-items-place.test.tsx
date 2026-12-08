import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { answerToMarkdown } from "@/lib/ask-port";
import type { Answer } from "@/lib/types";
import { AnswerCard } from "./answer-card";

const answer = {
  answer_id: "a1",
  question: "What do I need to do today?",
  conversation_id: "c1",
  outcome: "answered",
  latency_ms: 10,
  access_label: null,
  direct_answer: "These need you first:\n\n[[items]]\n\n- **Already done:** PO5712 is dated today.",
  facts: [],
  not_found: [],
  hidden: { count: 0, by_owner: [] },
  conflicts: [],
  freshness: { as_of: "2026-12-08T12:00:00Z" },
  cited: [],
  work_items: [{ title: "Reply", at: 0, items: [{ source: "Mail", who: "Venessa", when: "8 Dec", text: "Send Finspot the PO for 10K Muse" }] }],
} as unknown as Answer;

describe("an answer's items print where the block stood", () => {
  it("the items come right after the words that lead into them, and the mark is never shown", () => {
    render(<AnswerCard turn={{ id: "t", question: "q", phase: "done", streamed: "", answer }} />);
    const card = screen.getByTestId("simple-answer");
    const said = card.textContent ?? "";
    expect(said).not.toContain("[[items]]");
    const lead = said.indexOf("These need you first");
    const item = said.indexOf("Send Finspot the PO");
    const after = said.indexOf("Already done");
    expect(lead).toBeGreaterThanOrEqual(0);
    expect(item).toBeGreaterThan(lead);
    expect(after).toBeGreaterThan(item);
    expect(screen.getAllByTestId("work-items")).toHaveLength(1);
  });

  it("a copied answer writes the items in their place", () => {
    const md = answerToMarkdown(answer);
    expect(md).not.toContain("[[items]]");
    expect(md.indexOf("Send Finspot")).toBeGreaterThan(md.indexOf("These need you first"));
    expect(md.indexOf("Already done")).toBeGreaterThan(md.indexOf("Send Finspot"));
  });
});
