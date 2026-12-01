"use client";

import { Check, ThumbsDown, ThumbsUp } from "@/lib/icons";
import { useId, useState } from "react";
import { sendFeedback } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import type { FeedbackRequest } from "@/lib/types";

/** The longest note or expected answer kept (the API's bound). */
export const FEEDBACK_MAX = 20000;

const REASONS = [
  "Didn't open PDF / attachment",
  "Wrong link or record",
  "Wrong number",
  "Missing a source",
  "Out of date",
  "Didn't answer the question",
];

type State = "idle" | "up-sent" | "down-open" | "down-sent" | "sending";

/** The API's note field: chosen reasons first, then the person's words. */
export function feedbackNote(reasons: string[], note: string): string | undefined {
  const parts = [reasons.length ? `[${reasons.join("; ")}]` : "", note.trim()].filter(Boolean);
  return parts.length ? parts.join(" ").slice(0, FEEDBACK_MAX) : undefined;
}

/** The thumbs-down body: reasons and words, the claims marked wrong, the right answer. */
export function downBody(answerId: string, reasons: string[], note: string, claims: number[], expected: string, review = false): FeedbackRequest {
  const body: FeedbackRequest = { answer_id: answerId, rating: -1, note: feedbackNote(reasons, note) };
  if (claims.length) body.claims = [...claims].sort((a, b) => a - b);
  if (expected.trim()) body.expected = expected.trim().slice(0, FEEDBACK_MAX);
  if (review) body.review = true;
  return body;
}

/**
 * Was this answer right: a thumbs up, or a thumbs down that opens what was wrong (reasons,
 * the claims that were wrong, what you expected and, optionally, the right answer). The server
 * attaches the question, the answer and its citations; the right answer becomes an eval
 * candidate for review.
 */
export function Feedback({ answerId, facts = [] }: { answerId: string; facts?: string[] }) {
  const [state, setState] = useState<State>("idle");
  const [reasons, setReasons] = useState<string[]>([]);
  const [note, setNote] = useState("");
  const [claims, setClaims] = useState<number[]>([]);
  const [expected, setExpected] = useState("");
  const [review, setReview] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const noteId = useId();
  const expectedId = useId();

  async function submit(rating: 1 | -1) {
    setError(null);
    const prev = state;
    setState("sending");
    try {
      await sendFeedback(rating === -1 ? downBody(answerId, reasons, note, claims, expected, review) : { answer_id: answerId, rating });
      setState(rating === 1 ? "up-sent" : "down-sent");
    } catch (e) {
      setError(plainError(e));
      setState(prev === "sending" ? "idle" : prev);
    }
  }

  if (state === "up-sent" || state === "down-sent") {
    return (
      <p role="status" className="inline-flex h-7 items-center gap-1.5 px-2 text-[12px] text-muted" data-testid="feedback-thanks">
        <Check className="size-3.5" strokeWidth={2} aria-hidden />
        {state === "up-sent" ? "Marked correct" : "Sent to the Workbench team"}
      </p>
    );
  }

  const quiet = "inline-flex h-7 items-center gap-1.5 rounded-lg border border-transparent px-2 py-1 text-[12px] font-medium text-muted transition-all duration-150 hover:border-border hover:bg-surface-2 hover:text-fg active:scale-[0.98] disabled:opacity-50 cursor-pointer [&_svg]:size-3.5";
  return (
    <div className="contents" data-testid="feedback">
      <button type="button" aria-label="Yes, this answer was right" title="Was this right? Yes" onClick={() => submit(1)} disabled={state === "sending"} className={quiet}>
        <ThumbsUp strokeWidth={2} aria-hidden />
        <span className="max-sm:hidden">Correct</span>
      </button>
      <button
        type="button"
        aria-label="No, something was wrong"
        aria-expanded={state === "down-open"}
        title="Was this right? No"
        onClick={() => setState(state === "down-open" ? "idle" : "down-open")}
        disabled={state === "sending"}
        className={cn(quiet, state === "down-open" && "border-border bg-surface-2 text-fg")}
      >
        <ThumbsDown strokeWidth={2} aria-hidden />
        <span className="max-sm:hidden">Wrong</span>
      </button>
      {state === "down-open" && (
        <form
          className="order-last mt-1 w-full space-y-4 rounded-xl bg-bg p-4 shadow-lift"
          onSubmit={(e) => {
            e.preventDefault();
            void submit(-1);
          }}
        >
          <fieldset>
            <legend className="mb-2.5 text-[13px] font-medium">What was wrong?</legend>
            <div className="flex flex-wrap gap-1.5">
              {REASONS.map((r) => {
                const on = reasons.includes(r);
                return (
                  <button
                    key={r}
                    type="button"
                    aria-pressed={on}
                    onClick={() => setReasons(on ? reasons.filter((x) => x !== r) : [...reasons, r])}
                    className={cn(
                      "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12px] cursor-pointer",
                      on ? "bg-accent-soft font-medium text-fg" : "bg-surface-2 text-fg hover:bg-[color-mix(in_srgb,var(--fg)_10%,transparent)]",
                    )}
                  >
                    {on && <Check className="size-3" strokeWidth={2.4} aria-hidden />}
                    {r}
                  </button>
                );
              })}
            </div>
          </fieldset>
          {facts.length > 0 && (
            <fieldset data-testid="feedback-claims">
              <legend className="mb-2 text-[13px] font-medium">Which part? (optional)</legend>
              <div className="space-y-0.5">
                {facts.slice(0, 12).map((f, i) => {
                  const on = claims.includes(i);
                  return (
                    <label key={i} className="flex cursor-pointer items-start gap-2 rounded-md px-1.5 py-1 text-[12px] leading-[17px] hover:bg-hover">
                      <input
                        type="checkbox"
                        checked={on}
                        onChange={() => setClaims(on ? claims.filter((x) => x !== i) : [...claims, i])}
                        className="mt-px size-3.5 shrink-0 accent-[var(--accent)]"
                      />
                      <span className="line-clamp-2">{f}</span>
                    </label>
                  );
                })}
              </div>
            </fieldset>
          )}
          <div>
            <label htmlFor={noteId} className="sr-only">
              What was wrong, or what did you expect?
            </label>
            <textarea
              id={noteId}
              value={note}
              onChange={(e) => setNote(e.target.value)}
              onKeyDown={(e) => {
                if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
                  e.preventDefault();
                  void submit(-1);
                }
              }}
              rows={2}
              maxLength={FEEDBACK_MAX}
              placeholder="What was wrong, or what did you expect? (⌘↵ to send)"
              className="w-full resize-none rounded-lg bg-surface px-3 py-2 text-[13px] leading-5 placeholder:text-faint focus:outline-2 focus:outline-ring"
            />
          </div>
          <div>
            <label htmlFor={expectedId} className="mb-1.5 block text-[12px] text-muted">
              The right answer is <span className="text-faint">(optional)</span>
            </label>
            <input
              id={expectedId}
              value={expected}
              onChange={(e) => setExpected(e.target.value)}
              maxLength={FEEDBACK_MAX}
              placeholder="e.g. 12 Nov, or $4,820"
              className="h-8 w-full rounded-lg bg-surface px-3 text-[13px] placeholder:text-faint focus:outline-2 focus:outline-ring"
            />
          </div>
          <label className="flex items-center gap-2 text-[12px] text-muted">
            <input type="checkbox" checked={review} onChange={(e) => setReview(e.target.checked)} />
            Ask a person to review this answer (the right answer above is the fix they are asked to approve)
          </label>
          <div className="flex items-center justify-end gap-1">
            <button type="button" onClick={() => setState("idle")} className="inline-flex h-8 items-center rounded-lg px-3 text-[13px] text-muted hover:bg-hover hover:text-fg cursor-pointer">
              Cancel
            </button>
            <button
              type="submit"
              disabled={reasons.length === 0 && note.trim() === "" && claims.length === 0 && expected.trim() === ""}
              className="inline-flex h-8 items-center rounded-lg bg-accent px-3 text-[13px] font-medium text-accent-fg hover:brightness-110 disabled:opacity-100 disabled:bg-surface-2 disabled:text-muted disabled:border disabled:border-border cursor-pointer disabled:cursor-default"
            >
              Submit feedback
            </button>
          </div>
        </form>
      )}
      {error && (
        <p role="alert" className="order-last w-full text-[12px] text-fg">
          {error}
        </p>
      )}
    </div>
  );
}
