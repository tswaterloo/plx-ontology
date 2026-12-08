"use client";

import { useState, type ReactNode } from "react";
import { checkNote } from "@/lib/api";
import type { Answer } from "@/lib/types";
import { inlines } from "@/lib/markdown";
import { Inlines } from "./rich-text";

export type Extras = NonNullable<Answer["extras"]>;

/** True when the host printed anything under the answer from its ledger. */
export function hasExtras(extras: Answer["extras"]): extras is Extras {
  return !!extras && ((extras.why ?? []).length > 0 || (extras.options ?? []).length > 0 || (extras.also_found ?? []).length > 0
    || (extras.assumptions ?? []).length > 0 || (extras.notes ?? []).length > 0);
}

function Heading({ children }: { children: ReactNode }) {
  return <h3 className="mb-1 text-[13px] font-semibold text-fg">{children}</h3>;
}

type AnswerNote = NonNullable<Extras["notes"]>[number];

const USED: Record<AnswerNote["used"], string> = { read: "read", added: "added", checked: "checked" };

/** One data notebook note the answer's session used: its text, its status, and (when the reader
 * may) a way to say whether it holds, which the server records as theirs. */
function NoteLine({ note }: { note: AnswerNote }) {
  const [status, setStatus] = useState(note.status);
  const [open, setOpen] = useState(note.can_check ?? false);
  const [failed, setFailed] = useState(false);
  const say = async (holds: boolean) => {
    setFailed(false);
    try {
      const got = await checkNote(note.id, { holds });
      setStatus(got.status);
      setOpen(false);
    } catch {
      setFailed(true);
    }
  };
  return (
    <li data-testid="extras-note">
      <span>{note.text}</span>
      <span className="ml-1 text-[12px] text-muted" data-testid="extras-note-status">({status}, {USED[note.used]})</span>
      {open && (
        <span className="ml-2 text-[12px]">
          <button type="button" className="underline" onClick={() => say(true)}>Holds</button>
          <button type="button" className="ml-2 underline" onClick={() => say(false)}>Doesn&apos;t hold</button>
        </span>
      )}
      {failed && <span className="ml-2 text-[12px] text-muted">Not saved; try again.</span>}
    </li>
  );
}

/**
 * What the host prints under an answer: the choices it rests on ("Assumptions", the model's own
 * words), the data notebook's notes its session read, added or checked, and from the session's
 * own ledger "Why" and "Options"
 * (only for a decision-shaped question) and "Also found" (facts found but not stated). The
 * text is the server's, already tied to the records; `mark` puts the answer's source numbers
 * after the sentences a source backs, as in the answer itself.
 */
export function AnswerExtras({ extras, mark = (s) => s }: { extras: Extras; mark?: (s: string) => string }) {
  const why = extras.why ?? [];
  const options = extras.options ?? [];
  const found = extras.also_found ?? [];
  const more = extras.also_found_more ?? 0;
  const assumed = extras.assumptions ?? [];
  const noted = extras.notes ?? [];
  const line = (s: string) => <Inlines xs={inlines(mark(s))} />;
  return (
    <div className="space-y-3 text-[14px] leading-snug" data-testid="answer-extras">
      {assumed.length > 0 && (
        <section aria-label="Assumptions" data-testid="extras-assumptions">
          <Heading>Assumptions</Heading>
          <ul className="list-disc space-y-0.5 pl-5">
            {assumed.map((a, i) => <li key={i}>{line(a)}</li>)}
          </ul>
        </section>
      )}
      {noted.length > 0 && (
        <section aria-label="Notebook" data-testid="extras-notes">
          <Heading>From the data notebook</Heading>
          <ul className="list-disc space-y-0.5 pl-5">
            {noted.map((n) => <NoteLine key={n.id} note={n} />)}
          </ul>
        </section>
      )}
      {why.length > 0 && (
        <section aria-label="Why" data-testid="extras-why">
          <Heading>Why</Heading>
          <ul className="list-disc space-y-0.5 pl-5">
            {why.map((w, i) => <li key={i}>{line(w)}</li>)}
          </ul>
        </section>
      )}
      {options.length > 0 && (
        <section aria-label="Options" data-testid="extras-options">
          <Heading>Options</Heading>
          <ul className="space-y-1.5">
            {options.map((o, i) => (
              <li key={i} data-testid="extras-option">
                <span className="font-medium">{line(o.option)}</span>
                {o.tradeoff && <span className="text-muted">{" "}{line(o.tradeoff)}</span>}
                {(o.figures ?? []).length > 0 && (
                  <span className="num ml-1 text-muted">{(o.figures ?? []).map((f, k) => <span key={k} className="ml-1">{line(f)}</span>)}</span>
                )}
              </li>
            ))}
          </ul>
        </section>
      )}
      {found.length > 0 && (
        <section aria-label="Also found" data-testid="extras-also-found">
          <Heading>Also found</Heading>
          <ul className="list-disc space-y-0.5 pl-5">
            {found.map((f, i) => <li key={i}>{line(f)}</li>)}
          </ul>
          {more > 0 && (
            <p className="mt-0.5 text-[12px] text-muted" data-testid="extras-more">
              {more} more {more === 1 ? "fact is" : "facts are"} under Needs review.
            </p>
          )}
        </section>
      )}
    </div>
  );
}
