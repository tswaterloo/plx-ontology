"use client";

// Which alert types are yours (owner 12-08: people, not boxes). No department or job title
// decides it: you choose, and until you do, the types suggested from what the Workbench noted
// about your work reach you, each with why. Your word is remembered and outranks a suggestion.
import { useCallback, useEffect, useState } from "react";
import { getAlertAudience, setAlertAudience } from "@/lib/api";
import { plainError } from "@/lib/errors";
import type { AlertAudience, AlertAudienceType } from "@/lib/types";

type Choice = "mine" | "not_mine" | null;

const OPTIONS: { value: Choice; label: string }[] = [
  { value: "mine", label: "Mine" },
  { value: "not_mine", label: "Not mine" },
  { value: null, label: "Suggest" },
];

function stateLine(t: AlertAudienceType): string {
  if (t.choice === "mine") return "You chose it.";
  if (t.choice === "not_mine") return "You said it is not yours.";
  if (t.suggested) return t.suggested;
  return t.routed ? "You see every alert type." : "Not chosen and not suggested for you.";
}

/** The alert types with your choice for each; ``readOnly`` while viewing as someone. */
export function AlertAudienceSection({ readOnly = false, onChanged }: { readOnly?: boolean; onChanged?: () => void }) {
  const [data, setData] = useState<AlertAudience | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const load = useCallback(() => {
    const ctl = new AbortController();
    setProblem(null);
    getAlertAudience(ctl.signal).then(setData, (e) => !ctl.signal.aborted && setProblem(plainError(e)));
    return () => ctl.abort();
  }, []);
  useEffect(load, [load]);
  const choose = async (t: AlertAudienceType, choice: Choice) => {
    setBusy(t.event_type);
    setProblem(null);
    try {
      setData(await setAlertAudience(t.event_type, choice));
      onChanged?.();
    } catch (e) {
      setProblem(plainError(e));
    } finally {
      setBusy(null);
    }
  };
  if (problem && !data) return <p role="alert" className="text-[12.5px] text-late">{problem}</p>;
  if (!data) return <p className="text-[12.5px] text-muted">Reading which alerts are yours</p>;
  const yours = data.types.filter((t) => t.routed);
  return (
    <section aria-labelledby="audience-title" data-testid="alert-audience">
      <h2 id="audience-title" className="text-[15px] font-semibold">Which alerts are yours</h2>
      <p className="mt-0.5 text-[12px] text-muted">
        {yours.length ? `${yours.length} of ${data.types.length} alert types reach you.` : "No alert types reach you yet: choose the ones that are yours."}{" "}
        Items about your own records reach you whatever you choose.
      </p>
      {!data.suggestions_read && <p className="mt-1 text-[12px] text-late">The suggestions from your work could not be read just now; your own choices still hold.</p>}
      {problem && <p role="alert" className="mt-1 text-[12px] text-late">{problem}</p>}
      <ul className="mt-2 divide-y divide-[var(--w-line)]">
        {data.types.map((t) => (
          <li key={t.event_type} className="flex items-start justify-between gap-3 py-2" data-testid={`audience-${t.event_type}`}>
            <div className="min-w-0">
              <p className="text-[13px] font-medium">{t.label}</p>
              <p className="text-[12px] leading-[17px] text-muted">{stateLine(t)}</p>
            </div>
            {!readOnly && (
              <div className="flex shrink-0 gap-1" role="group" aria-label={`Is "${t.label}" yours?`}>
                {OPTIONS.map((o) => (
                  <button
                    key={String(o.value)}
                    type="button"
                    className={`btn btn-sm ${t.choice === o.value ? "btn-primary" : "btn-quiet"}`}
                    aria-pressed={t.choice === o.value}
                    disabled={busy === t.event_type}
                    onClick={() => void choose(t, o.value)}
                  >
                    {o.label}
                  </button>
                ))}
              </div>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}
