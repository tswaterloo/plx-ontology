"use client";

// A question the running Ask asked the person (plx.ask_person). The run waits on it: a pick
// or the person's own words go back to the same run (POST /api/ask/runs/<id>/answer) and the
// answer goes on from there. The question comes on the run's stream, and again on a
// reattach after a reload, so it survives one. Once answered it stays in the thread as a
// plain line: what was asked and what they said.

import { useState } from "react";
import { answerAskPerson } from "@/lib/api";
import type { AskPersonAnswered, AskPersonEvent } from "@/lib/types";
import { Button } from "./ui/button";

const NOT_SENT: Record<Exclude<AskPersonAnswered["outcome"], "answered">, string> = {
  not_pending: "This question is no longer waiting for an answer.",
  unknown: "This question is no longer waiting for an answer.",
  no_person: "This question is no longer waiting for an answer.",
  bad_option: "That option is not one of this question's. Pick again.",
  no_other: "This question takes one of its options.",
  empty: "Write an answer first.",
};

export function AskPersonCard({ ask, conversationId }: { ask: AskPersonEvent; conversationId?: string | null }) {
  const [text, setText] = useState("");
  const [sending, setSending] = useState(false);
  const [sent, setSent] = useState<string | null>(null);
  const [said, setSaid] = useState<string | null>(null);
  const options = ask.options ?? [];
  const locked = sending || sent !== null || !conversationId;

  const send = async (reply: { option: number } | { text: string }, words: string) => {
    if (!conversationId || locked) return;
    setSending(true);
    setSaid(null);
    try {
      const got = await answerAskPerson(conversationId, { question_id: ask.question_id, ...reply });
      if (got.outcome === "answered") setSent(words);
      else setSaid(NOT_SENT[got.outcome]);
    } catch {
      setSaid("Your answer didn't reach the Workbench. Try again.");
    } finally {
      setSending(false);
    }
  };

  return (
    <section
      className="rounded-xl border border-border bg-surface/85 px-3.5 py-2.5 shadow-sm"
      data-testid="ask-person"
      aria-label="A question for you"
    >
      <p className="mb-2 text-[13.5px] font-medium text-fg">{ask.question}</p>
      <div className="flex flex-wrap gap-2">
        {options.map((o, i) => (
          <button
            key={o.label}
            type="button"
            disabled={locked}
            onClick={() => void send({ option: i }, o.label)}
            data-testid="ask-person-option"
            className="inline-flex min-h-8 flex-col items-start rounded-lg border border-border-strong/80 bg-bg px-3 py-1.5 text-left text-[13px] font-medium text-fg shadow-sm transition-colors hover:border-accent/60 hover:bg-accent-soft/50 hover:text-accent disabled:cursor-default disabled:opacity-50 cursor-pointer"
          >
            <span>{o.label}</span>
            {o.description ? <span className="text-[12px] font-normal text-muted">{o.description}</span> : null}
          </button>
        ))}
      </div>
      {ask.allow_other !== false && (
        <form
          className="mt-2 flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            const words = text.trim();
            if (words) void send({ text: words }, words);
          }}
        >
          <label className="sr-only" htmlFor={`ask-person-${ask.question_id}`}>
            Something else
          </label>
          <input
            id={`ask-person-${ask.question_id}`}
            className="min-w-0 flex-1 rounded-lg border border-border-strong bg-bg px-3 py-1.5 text-[13px] outline-none focus:border-accent"
            value={text}
            maxLength={400}
            disabled={locked}
            onChange={(e) => setText(e.target.value)}
            placeholder="Something else"
          />
          <Button size="sm" type="submit" disabled={locked || !text.trim()} loading={sending}>
            Answer
          </Button>
        </form>
      )}
      <p className="mt-2 text-[12px] text-muted" data-testid="ask-person-footer">
        Ask never needs passwords, codes or payment details.
      </p>
      {sent !== null && (
        <p className="mt-2 text-[12.5px] text-muted" role="status">
          Going on with: {sent}
        </p>
      )}
      {said && (
        <p className="mt-2 text-[12.5px] text-muted" role="alert">
          {said}
        </p>
      )}
    </section>
  );
}

/** What the run asked and what the person said, in the thread once it is no longer waiting. */
export function AskedPerson({ asks }: { asks: readonly AskPersonEvent[] }) {
  const done = asks.filter((a) => a.state !== "pending");
  if (done.length === 0) return null;
  return (
    <div className="mb-3 space-y-1 border-l-2 border-border pl-3 text-[13px]" data-testid="asked-person">
      {done.map((a) => (
        <p key={a.question_id} className="text-muted">
          <span>{a.question}</span>{" "}
          <span className="text-fg">
            {a.state === "answered" ? a.answer : a.state === "stopped" ? "Stopped before you answered." : "Not answered."}
          </span>
        </p>
      ))}
    </div>
  );
}
