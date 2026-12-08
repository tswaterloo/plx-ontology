"use client";

// What the Workbench noted about the reader's own work from what they do (operator_api/people_map.py):
// each note with what it rests on, theirs to agree with, dispute or correct in their own words. A
// correction is kept as their word and outranks what was inferred. Notes about them they may not read
// (they cite records outside their access) are counted, not shown.
import { useCallback, useEffect, useState } from "react";
import { checkNote, correctMyNotes, getPersonNotes, type PersonNote, type PersonNotes } from "@/lib/api";
import { plainError } from "@/lib/errors";

function rests(note: PersonNote): string {
  const counts = note.evidence
    .map((e) => (typeof e.what === "string" ? e.what : null))
    .filter((w): w is string => !!w);
  return counts.length ? `From ${counts.join("; ")}` : "";
}

function NoteRow({ note, onChanged }: { note: PersonNote; onChanged: () => void }) {
  const [fixing, setFixing] = useState(false);
  const [text, setText] = useState("");
  const [problem, setProblem] = useState<string | null>(null);
  const say = async (holds: boolean, said?: string) => {
    setProblem(null);
    try {
      await checkNote(note.id, { holds, said: said ?? null });
      setFixing(false);
      onChanged();
    } catch (error) {
      setProblem(plainError(error));
    }
  };
  const state = note.outranked ? "you corrected this" : note.faded ? "faded: nothing recent shows it" : note.status === "confirmed" ? `confirmed by ${note.confirmed_by ?? "a person"}` : note.source === "person" ? "your words" : "noted from your work, not yet confirmed";
  return (
    <li className="border-t border-border pt-2 text-[13px]" data-testid="person-note">
      <p className={note.faded || note.outranked ? "text-muted" : "text-fg"}>{note.text}</p>
      <p className="mt-0.5 text-[12px] text-muted" title={rests(note)}>{state}{note.supported_at ? `, last seen ${note.supported_at}` : ""}</p>
      {note.can_check && !note.outranked && note.source !== "person" ? (
        <div className="mt-1 flex flex-wrap items-center gap-3 text-[12px]">
          <button type="button" className="underline" onClick={() => void say(true)}>Holds</button>
          <button type="button" className="underline" onClick={() => setFixing((o) => !o)}>Doesn&apos;t hold</button>
        </div>
      ) : null}
      {fixing ? (
        <form className="mt-1.5 flex flex-wrap gap-2" onSubmit={(e) => { e.preventDefault(); void say(false, text.trim() || undefined); }}>
          <input value={text} onChange={(e) => setText(e.target.value)} placeholder="What is right instead (optional)" aria-label="What is right instead"
            className="h-8 min-w-[240px] flex-1 rounded-md border border-border bg-surface px-2.5 text-[13px]" />
          <button type="submit" className="h-8 rounded-md border border-border px-3 text-[13px] hover:bg-hover">Save</button>
        </form>
      ) : null}
      {problem ? <p role="alert" className="text-[12px] text-late">{problem}</p> : null}
    </li>
  );
}

export function AboutYourWork() {
  const [data, setData] = useState<PersonNotes | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const load = useCallback(() => {
    getPersonNotes("me").then(setData, setError);
  }, []);
  useEffect(() => { load(); }, [load]);
  const add = async () => {
    if (!text.trim()) return;
    try {
      await correctMyNotes(text.trim());
      setText("");
      load();
    } catch (e) {
      setError(e);
    }
  };
  return (
    <section className="mt-8" data-testid="about-your-work">
      <button type="button" className="text-[12px] font-semibold uppercase tracking-wide text-muted hover:text-fg" aria-expanded={open} onClick={() => setOpen((o) => !o)}>
        What the Workbench knows about your work{data ? ` (${data.notes.length})` : ""}
      </button>
      {open ? (
        <div className="mt-2 space-y-2">
          {error && !data ? <p role="alert" className="text-[13px] text-late">{plainError(error)}</p> : null}
          {data && data.notes.length === 0 ? <p className="text-[13px] text-muted">Nothing is noted about your work yet.</p> : null}
          {data ? (
            <ul className="space-y-2">
              {data.notes.map((n) => <NoteRow key={n.id} note={n} onChanged={load} />)}
            </ul>
          ) : null}
          {data && data.hidden > 0 ? <p className="text-[12px] text-muted">{data.hidden} more {data.hidden === 1 ? "note cites" : "notes cite"} records you cannot open, so {data.hidden === 1 ? "it is" : "they are"} not shown.</p> : null}
          <form className="flex flex-wrap gap-2 pt-1" onSubmit={(e) => { e.preventDefault(); void add(); }}>
            <input value={text} onChange={(e) => setText(e.target.value)} placeholder="Add or correct something about your work" aria-label="Add or correct something about your work"
              className="h-8 min-w-[260px] flex-1 rounded-md border border-border bg-surface px-2.5 text-[13px]" />
            <button type="submit" disabled={!text.trim()} className="h-8 rounded-md border border-border px-3 text-[13px] hover:bg-hover disabled:opacity-50">Save</button>
          </form>
        </div>
      ) : null}
    </section>
  );
}
