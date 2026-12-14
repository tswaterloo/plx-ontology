import type { ReactNode } from "react";
import type { Answer } from "@/lib/types";
import { inlines } from "@/lib/markdown";
import { Inlines } from "./rich-text";

export type Extras = NonNullable<Answer["extras"]>;

/** True when the answer has options to weigh; its why, assumptions and what else was found are
 * in its panel's How I got this (``answer-context``). */
export function hasExtras(extras: Answer["extras"]): extras is Extras {
  return !!extras && (extras.options ?? []).length > 0;
}

function Heading({ children }: { children: ReactNode }) {
  return <h3 className="mb-1 text-[13px] font-semibold text-fg">{children}</h3>;
}

/** The answer's options, each with its trade-off and figures; `mark` puts the answer's source
 * numbers after the sentences a source backs, as in the answer itself. */
export function AnswerExtras({ extras, mark = (s) => s }: { extras: Extras; mark?: (s: string) => string }) {
  const options = extras.options ?? [];
  const line = (s: string) => <Inlines xs={inlines(mark(s))} />;
  return (
    <div className="space-y-3 text-[14px] leading-snug" data-testid="answer-extras">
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
    </div>
  );
}
