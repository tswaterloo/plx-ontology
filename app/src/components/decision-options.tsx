"use client";

// A decision as choices A, B, C, D plus Other: each says why it fits, what choosing it does and
// its risk. Choosing carries the decision forward: a choice with a written reply puts that reply
// in the draft to check and send; any other choice (or your own words under Other) drafts the
// reply or change from it, for you to confirm. Nothing is sent from here.
import { useState } from "react";
import type { DecisionOption } from "@/lib/api";

export function optionLetter(i: number): string {
  return String.fromCharCode(65 + i);
}

function splitQuestionLead(question: string): { lead: string; body: string } {
  const clean = question.trim();
  if (clean.length <= 110) return { lead: clean, body: "" };
  const match = clean.match(/^(.{20,120}?[.?!])\s+([\s\S]+)$/);
  if (match) return { lead: match[1].trim(), body: match[2].trim() };
  return { lead: "", body: clean };
}

export function DecisionOptions({
  question,
  options,
  chosenReply,
  onChoose,
  onOther,
  busy,
  readOnly,
  readOnlyTip,
  testId = "decision-options",
}: {
  question?: string | null;
  options: DecisionOption[];
  /** The draft as it stands: the option whose reply it is shows as chosen. */
  chosenReply?: string;
  onChoose: (option: DecisionOption) => void;
  onOther: (text: string) => void;
  busy?: boolean;
  readOnly?: boolean;
  readOnlyTip?: string;
  testId?: string;
}) {
  const [other, setOther] = useState("");
  if (options.length === 0) return null;
  const qParts = question ? splitQuestionLead(question) : null;
  return (
    <section className="scroll-mt-5 space-y-2.5 pt-1" data-testid={testId} aria-label={question || "Choose an answer"}>
      {qParts && (
        <div className="space-y-1">
          {qParts.lead && <p className="text-[14px] font-semibold leading-[20px] text-[var(--w-ink)]">{qParts.lead}</p>}
          {qParts.body && <p className="text-[14px] font-normal leading-relaxed text-[var(--w-ink)]/90">{qParts.body}</p>}
        </div>
      )}
      <ol className="space-y-1.5">
        {options.map((o, i) => {
          const letter = optionLetter(i);
          const reply = (o.reply ?? "").trim();
          const chosen = Boolean(reply) && chosenReply === o.reply;
          return (
            <li
              key={`${letter}:${o.label}`}
              data-testid="decision-option"
              className={`scroll-mt-4 rounded-[10px] border px-3 py-2 ${chosen ? "border-[var(--w-accent)] bg-[var(--w-well)]" : "border-[var(--w-line)]"}`}
            >
              <div className="flex items-start gap-2.5">
                <span className="mt-0.5 inline-flex size-6 shrink-0 items-center justify-center rounded-md border border-[var(--w-line)] text-[12.5px] font-semibold text-[var(--w-ink-2)]">
                  {letter}
                </span>
                <div className="min-w-0 flex-1 space-y-0.5">
                  <p className="text-[14px] font-medium text-[var(--w-ink)]">
                    {o.label}
                    {o.recommended && (
                      <span className="ml-2 rounded bg-[var(--w-well)] px-1.5 py-0.5 text-[11px] font-semibold text-[var(--w-ink-2)]" data-testid="decision-recommended">
                        Recommended
                      </span>
                    )}
                  </p>
                  {o.why && <p className="text-[12.5px] text-[var(--w-ink-2)]"><span className="font-medium">Why: </span>{o.why}</p>}
                  <p className="text-[12.5px] text-[var(--w-ink-2)]" data-testid="decision-does">
                    <span className="font-medium">Does: </span>
                    {reply ? `puts this reply in the draft to check and send: "${reply.length > 140 ? `${reply.slice(0, 139)}…` : reply}"` : "drafts the reply from this choice for you to confirm."}
                  </p>
                  {o.risk && <p className="text-[12.5px] text-[var(--w-ink-2)]"><span className="font-medium">Risk: </span>{o.risk}</p>}
                </div>
                <button
                  type="button"
                  className="btn shrink-0"
                  disabled={readOnly || busy}
                  title={readOnly ? readOnlyTip : undefined}
                  aria-pressed={chosen}
                  onClick={() => onChoose(o)}
                  data-testid="decision-choose"
                >
                  {chosen ? "Chosen" : `Choose ${letter}`}
                </button>
              </div>
            </li>
          );
        })}
      </ol>
      <div className="flex flex-wrap items-center gap-2 pl-[34px]" data-testid="decision-other">
        <label className="sr-only" htmlFor={`${testId}-other`}>Other answer</label>
        <input
          id={`${testId}-other`}
          value={other}
          onChange={(e) => setOther(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !readOnly && !busy && other.trim()) {
              e.preventDefault();
              onOther(other.trim());
              setOther("");
            }
          }}
          placeholder="Other: say what you want instead"
          className="min-w-0 flex-1 rounded-[8px] border border-[var(--w-line)] bg-transparent px-2.5 py-1.5 text-[13.5px] outline-none"
          disabled={readOnly || busy}
        />
        <button
          type="button"
          className="btn"
          disabled={readOnly || busy || !other.trim()}
          onClick={() => {
            onOther(other.trim());
            setOther("");
          }}
        >
          Use this
        </button>
      </div>
    </section>
  );
}
