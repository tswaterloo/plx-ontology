import type { ReactNode } from "react";
import type { Answer } from "@/lib/types";
import { inlines } from "@/lib/markdown";
import { Inlines } from "./rich-text";

export type Extras = NonNullable<Answer["extras"]>;

/** True when the host printed anything under the answer from its ledger. */
export function hasExtras(extras: Answer["extras"]): extras is Extras {
  return !!extras && ((extras.why ?? []).length > 0 || (extras.options ?? []).length > 0 || (extras.also_found ?? []).length > 0);
}

function Heading({ children }: { children: ReactNode }) {
  return <h3 className="mb-1 text-[13px] font-semibold text-fg">{children}</h3>;
}

/**
 * What the host prints under an answer from the session's own ledger: "Why" and "Options"
 * (only for a decision-shaped question) and "Also found" (facts found but not stated). The
 * text is the server's, already tied to the records; `mark` puts the answer's source numbers
 * after the sentences a source backs, as in the answer itself.
 */
export function AnswerExtras({ extras, mark = (s) => s }: { extras: Extras; mark?: (s: string) => string }) {
  const why = extras.why ?? [];
  const options = extras.options ?? [];
  const found = extras.also_found ?? [];
  const more = extras.also_found_more ?? 0;
  const line = (s: string) => <Inlines xs={inlines(mark(s))} />;
  return (
    <div className="space-y-3 text-[14px] leading-snug" data-testid="answer-extras">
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
