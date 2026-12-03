"use client";

// The work preview's first screen: what Assist already moved, led by the one decision it needs.
// Rows sit on one sheet split by rules; each opens the item full width. Every list reaches all
// of its rows ("Show all"), nothing is cut silently.
import { useState } from "react";
import { dayWords, type Moved, type MovedLists } from "./model";

const SHOWN = 6;

export function LeadDecision({ m, suggests, onOpen, you = "you" }: { m: Moved; suggests: string | null; onOpen: (key: string) => void; you?: string }) {
  return (
    <section aria-labelledby="wp-decision" className="rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-6 py-5" data-testid="wp-decision">
      <h2 id="wp-decision" className="text-[13px] text-[var(--w-ink-3)]">
        {m.kind === "decision" ? `The decision Assist needs from ${you}` : `Ready for ${you} first`}
      </h2>
      <p className="mt-1.5 max-w-[72ch] text-[16px] font-medium leading-6 text-[var(--w-ink)]">{m.noticed}</p>
      <p className="mt-1 max-w-[72ch] text-[14px] leading-6 text-[var(--w-ink-2)]">
        {suggests ? <>Assist suggests: {suggests}</> : m.prepared}
      </p>
      {(m.who || m.when) && (
        <p className="mt-1 text-[13px] text-[var(--w-ink-3)]">{[m.who && `From ${m.who}`, m.when && `prepared ${dayWords(m.when)}`].filter(Boolean).join(", ").replace(/^p/, "P")}</p>
      )}
      <button type="button" className="btn btn-primary mt-4" onClick={() => onOpen(m.key)} data-testid="wp-open-decision">
        {m.kind === "decision" ? "Open the decision" : "Open it"}
      </button>
    </section>
  );
}

export function MovedSection({ id, title, empty, rows, onOpen, skip }: { id: string; title: string; empty: string; rows: Moved[]; onOpen: (key: string) => void; skip?: string | null }) {
  const [all, setAll] = useState(false);
  const list = rows.filter((r) => r.key !== skip);
  const shown = all ? list : list.slice(0, SHOWN);
  return (
    <section aria-labelledby={id} className="space-y-2" data-testid={id}>
      <h2 id={id} className="text-[16px] font-semibold text-[var(--w-ink)]">
        {title}
        {list.length > 0 && <span className="ml-2 text-[13px] font-normal text-[var(--w-ink-3)] tabular-nums">{list.length}</span>}
      </h2>
      {list.length === 0 ? (
        <p className="text-[14px] text-[var(--w-ink-2)]">{empty}</p>
      ) : (
        <ul className="divide-y divide-[var(--w-line)] overflow-hidden rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)]">
          {shown.map((r) => (
            <li key={r.key}>
              <button type="button" onClick={() => onOpen(r.key)} className="flex w-full items-start gap-6 px-5 py-3 text-left transition-colors hover:bg-[var(--w-hover)]" data-testid="wp-row">
                <span className="min-w-0 flex-1">
                  <span className="block text-[14px] font-medium leading-5 text-[var(--w-ink)]">{r.noticed}</span>
                  <span className="mt-0.5 block text-[13px] leading-5 text-[var(--w-ink-2)]">{r.prepared}</span>
                </span>
                <span className="shrink-0 pt-0.5 text-right text-[13px] leading-5 text-[var(--w-ink-3)]">
                  {r.who && !r.noticed.startsWith(r.who) && <span className="block">{r.who}</span>}
                  {r.when && <span className="block tabular-nums">{dayWords(r.when)}</span>}
                </span>
              </button>
            </li>
          ))}
        </ul>
      )}
      {list.length > SHOWN && (
        <button type="button" className="text-[13px] font-medium text-[var(--w-accent)] hover:underline" onClick={() => setAll((a) => !a)}>
          {all ? "Show fewer" : `Show all ${list.length}`}
        </button>
      )}
    </section>
  );
}

export function MovedLists({ lists, onOpen, skip, you = "you" }: { lists: MovedLists; onOpen: (key: string) => void; skip: string | null; you?: string }) {
  const self = you === "you";
  return (
    <>
      <MovedSection id="wp-ready" title={skip ? `Also ready for ${you}` : `Ready for ${you}`} empty={`Nothing else prepared is waiting on ${you}.`} rows={lists.ready} onOpen={onOpen} skip={skip} />
      <MovedSection id="wp-waiting" title="Waiting on others" empty={self ? "You are not waiting on anyone that Assist knows of." : `${you} is not waiting on anyone that Assist knows of.`} rows={lists.waiting} onOpen={onOpen} />
      <MovedSection id="wp-noticed" title="Assist noticed" empty={`Nothing new in the records needs a message from ${you}.`} rows={lists.noticed} onOpen={onOpen} />
    </>
  );
}
