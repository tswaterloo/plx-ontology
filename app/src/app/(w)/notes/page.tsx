"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { LoadProblem } from "@/components/ui/notice";
import { Pending } from "@/components/ui/skeleton";
import { Toolbar } from "@/components/ui/toolbar";
import { PageIntro } from "@/components/ui/page-intro";
import { AdminSectionTabs } from "@/components/ops-helpers";
import { useAuth } from "@/components/auth";
import { addNote, checkNote, getNotebook } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError, userMessage } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import { useListKeys } from "@/lib/list-keys";
import type { NotebookList, NotebookNote, NotebookStatus } from "@/lib/types";
import { judging } from "./judging";

const STATUS_WORDS: Record<NotebookStatus, string> = {
  candidate: "Candidate",
  confirmed: "Confirmed",
  unconfirmed: "Unconfirmed",
  disputed: "Disputed",
};
const STATUSES = Object.keys(STATUS_WORDS) as NotebookStatus[];

const SOURCE_WORDS: Record<NotebookNote["source"], string> = {
  ask: "Ask",
  correction: "A correction",
  seed: "Seeded",
  person: "Written by a person",
  activity: "From what a person does",
};

const STATUS_TONE: Record<NotebookStatus, string> = {
  candidate: "font-medium text-fg",
  confirmed: "font-medium text-ok",
  unconfirmed: "text-faint",
  disputed: "font-medium text-late",
};

/** Why a check the server kept did not move the note (the answer's `counted` is false). */
function notCounted(n: NotebookNote): string {
  return judging(n).why ?? "Your check was kept but did not change the note.";
}

function evidenceLine(e: Record<string, unknown>): string {
  const text = [e.what, e.document, e.basis, e.handle, e.person].find((v) => typeof v === "string" && v.trim());
  const kind = typeof e.kind === "string" ? e.kind.replace(/_/g, " ") : "";
  return [kind, typeof text === "string" ? text : ""].filter(Boolean).join(": ");
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <dt className="mb-1 text-[11px] font-medium leading-4 text-faint">{label}</dt>
      <dd className="text-[13px] leading-5 whitespace-pre-wrap">{children}</dd>
    </div>
  );
}

function Row({ n, on, onPick, children }: { n: NotebookNote; on: boolean; onPick: () => void; children?: React.ReactNode }) {
  const sub = [SOURCE_WORDS[n.source], n.yours ? "You" : n.by, n.about ? `About ${n.about_name || "a person"}` : null].filter(Boolean).join(" · ");
  return (
    <li>
      <a
        href={`#${n.id}`}
        data-row-link
        aria-current={on ? "true" : undefined}
        onClick={(ev) => {
          ev.preventDefault();
          onPick();
        }}
        onFocus={onPick}
        className={cn(
          "grid grid-cols-[minmax(0,1fr)_auto] items-start gap-x-2.5 px-4 py-3 outline-none transition-colors duration-150 focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/50 lg:px-5",
          on ? "bg-row-on" : "hover:bg-hover",
        )}
        data-testid="note-row"
      >
        <span className="min-w-0">
          <span className="line-clamp-2 text-[13px] leading-[18px] font-medium">{n.text}</span>
          <span className="mt-0.5 block truncate text-[12px] leading-4 text-muted">{sub}</span>
        </span>
        <span className="text-right text-[12px] leading-[18px] tabular-nums text-muted">
          <span className="block">{formatDateTime(n.at)}</span>
          <span className={cn("block", STATUS_TONE[n.status])}>{STATUS_WORDS[n.status]}</span>
        </span>
      </a>
      {on && children && <div className="border-t border-border/70 bg-bg lg:hidden">{children}</div>}
    </li>
  );
}

function Detail({ n, onChecked }: { n: NotebookNote; onChecked: (note: NotebookNote) => void }) {
  const [said, setSaid] = useState("");
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    setSaid("");
    setMessage(null);
    setError(null);
  }, [n.id]);
  const judge = judging(n);
  const evidence = (n.evidence ?? []).map((e) => evidenceLine(e)).filter(Boolean);

  async function check(holds: boolean) {
    setBusy(true);
    setError(null);
    setMessage(null);
    try {
      const done = await checkNote(n.id, holds, said.trim() || undefined);
      onChecked(done);
      setSaid("");
      setMessage(done.counted === false ? notCounted(done) : holds ? "Marked as holding." : "Marked as not holding.");
    } catch (e) {
      setError(userMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <article className="space-y-5 px-6 py-5" data-testid="note-detail" aria-label="Note detail">
      <header className="space-y-1.5 border-b border-border pb-4">
        <p className="text-[12px] text-muted">
          {SOURCE_WORDS[n.source]} · {n.yours ? "You" : n.by} · {formatDateTime(n.at)}
        </p>
        <h2 className="text-[15.5px] leading-6 font-semibold tracking-[-0.01em] whitespace-pre-wrap">{n.text}</h2>
        <p className="text-[12px] text-muted">
          Status: <span className={STATUS_TONE[n.status]}>{STATUS_WORDS[n.status]}</span>
          {n.status === "confirmed" && n.confirmed_by ? ` by ${n.confirmed_by}${n.confirmed_at ? `, ${formatDateTime(n.confirmed_at)}` : ""}` : ""}
        </p>
      </header>
      <div className="space-y-2" data-testid="note-judge">
        {judge.may ? (
          <>
            <label className="sr-only" htmlFor="note-said">
              What you know (optional)
            </label>
            <textarea
              id="note-said"
              value={said}
              onChange={(e) => setSaid(e.target.value)}
              maxLength={4000}
              rows={2}
              placeholder="What you know (optional)"
              className="w-full resize-y rounded-md border border-border bg-bg px-2.5 py-1.5 text-[13px] leading-5 text-fg placeholder:text-faint focus:outline-2 focus:outline-ring dark:bg-surface"
            />
            <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Does it hold">
              {([[true, "Holds", "confirmed"], [false, "Does not hold", "disputed"]] as const).map(([holds, label, status]) => (
                <button
                  key={label}
                  type="button"
                  role="radio"
                  aria-checked={n.status === status}
                  disabled={busy}
                  onClick={() => void check(holds)}
                  className={cn(
                    "inline-flex h-7 items-center rounded-md border px-2.5 text-[12px] transition-colors cursor-pointer disabled:cursor-default disabled:opacity-60",
                    n.status === status
                      ? "border-border-strong bg-surface-2 font-medium text-fg"
                      : "border-border bg-transparent text-muted hover:border-border-strong hover:text-fg",
                  )}
                >
                  {label}
                </button>
              ))}
            </div>
          </>
        ) : (
          <p className="text-[12px] leading-[18px] text-muted" data-testid="note-why-not">
            {judge.why}
          </p>
        )}
        {message && (
          <p role="status" className="text-[12px] text-muted" data-testid="note-check-result">
            {message}
          </p>
        )}
        {error && (
          <p role="alert" className="text-[12px] text-late">
            {error}
          </p>
        )}
      </div>
      <dl className="space-y-4">
        {n.about && <Field label="About">{n.about_name || "A person"}{n.faded ? " · nothing recent supports it" : ""}{n.outranked ? " · their own correction replaces it" : ""}</Field>}
        {(n.untrusted_by ?? []).length > 0 && (
          <Field label="Read outside text">
            <span className="block text-[12px] leading-[18px] text-muted" data-testid="note-untrusted">
              The session that wrote it had read mail, chat or file text, so weigh it with that in mind.
            </span>
          </Field>
        )}
        {n.retired && (
          <Field label="Retired">
            {[n.retired.at ? formatDateTime(String(n.retired.at)) : "", n.retired.by ? String(n.retired.by) : "", n.retired.why ? String(n.retired.why) : ""].filter(Boolean).join(" · ")}
          </Field>
        )}
        {n.evidence_check && (
          <Field label="Its check">
            {[`State: ${String(n.evidence_check.state ?? "unknown")}`, n.evidence_check.checked_at ? `last run ${formatDateTime(String(n.evidence_check.checked_at))}` : "", n.evidence_check.found_now != null ? `found ${String(n.evidence_check.found_now)}` : ""].filter(Boolean).join(" · ")}
          </Field>
        )}
        {(n.checks ?? []).length > 0 && (
          <Field label="Checks">
            <ul className="space-y-1.5">
              {(n.checks ?? []).map((c, i) => (
                <li key={`${c.at}-${i}`} className="text-[12px] leading-[18px]">
                  <span className="font-medium">{c.holds ? "Holds" : "Does not hold"}</span>
                  <span className="text-muted">
                    {" · "}
                    {c.by} · {formatDateTime(c.at)}
                  </span>
                  {c.said ? <span className="block text-muted">{c.said}</span> : null}
                </li>
              ))}
            </ul>
          </Field>
        )}
        {evidence.length > 0 && (
          <Field label="Evidence">
            <details className="text-[12px] leading-[18px]">
              <summary className="cursor-pointer select-none text-muted hover:text-fg">
                {evidence.length} {evidence.length === 1 ? "item" : "items"}
              </summary>
              <ul className="mt-1.5 space-y-1">
                {evidence.map((line, i) => (
                  <li key={i} className="break-words text-muted first-letter:uppercase">
                    {line}
                  </li>
                ))}
              </ul>
            </details>
          </Field>
        )}
      </dl>
    </article>
  );
}

function AddNote({ onAdded, onCancel }: { onAdded: (n: NotebookNote) => void; onCancel: () => void }) {
  const [text, setText] = useState("");
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  async function save() {
    setBusy(true);
    setError(null);
    try {
      onAdded(await addNote(text.trim(), open));
    } catch (e) {
      setError(userMessage(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <form
      className="space-y-2.5 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs"
      data-testid="note-add"
      onSubmit={(e) => {
        e.preventDefault();
        if (text.trim() && !busy) void save();
      }}
    >
      <label htmlFor="note-text" className="block text-[13.5px] font-semibold text-fg">
        Add a note
      </label>
      <p className="text-[12.5px] text-muted">A short fact about the company&apos;s data or systems, in plain words. It stays a candidate until someone else confirms it.</p>
      <textarea
        id="note-text"
        value={text}
        onChange={(e) => setText(e.target.value)}
        maxLength={4000}
        rows={3}
        autoFocus
        placeholder="For example: Sage keeps only the outstanding amount on a PO header."
        className="w-full resize-y rounded-md border border-border bg-bg px-2.5 py-1.5 text-[13px] leading-5 text-fg placeholder:text-faint focus:outline-2 focus:outline-ring dark:bg-surface"
      />
      <label className="flex items-start gap-2 text-[12.5px] leading-[18px] text-muted">
        <input type="checkbox" checked={open} onChange={(e) => setOpen(e.target.checked)} className="mt-0.5 cursor-pointer" />
        <span>Everyone may read it: it holds no finance, personal or pricing detail. Otherwise only people with your access to those can read it.</span>
      </label>
      {error && (
        <p role="alert" className="text-[12px] text-late">
          {error}
        </p>
      )}
      <div className="flex gap-1.5">
        <button type="submit" disabled={!text.trim() || busy} className="inline-flex h-7 items-center rounded-md border border-border-strong bg-surface-2 px-2.5 text-[12px] font-medium text-fg transition-colors cursor-pointer disabled:cursor-default disabled:opacity-60">
          {busy ? "Adding" : "Add note"}
        </button>
        <button type="button" onClick={onCancel} className="inline-flex h-7 items-center rounded-md px-2.5 text-[12px] text-muted hover:bg-hover hover:text-fg cursor-pointer">
          Cancel
        </button>
      </div>
    </form>
  );
}

const SELECT = "h-7 rounded-md border border-border bg-bg px-2 text-[12px] text-fg focus:outline-2 focus:outline-ring dark:bg-surface cursor-pointer";

/** Admin's Notes: the data notebook for the owner, to read, add to and judge. */
export default function NotesPage() {
  const { state } = useAuth();
  const owner = state.status === "signed-in" && !!state.me.owner;
  const [list, setList] = useState<NotebookList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [status, setStatus] = useState<NotebookStatus | "">("");
  const [source, setSource] = useState("");
  const [picked, setPicked] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [isDesktop, setIsDesktop] = useState(true);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mq = window.matchMedia("(min-width: 1024px)");
    const sync = () => setIsDesktop(mq.matches);
    sync();
    mq.addEventListener?.("change", sync);
    return () => mq.removeEventListener?.("change", sync);
  }, []);
  const listRef = useRef<HTMLUListElement>(null);
  useListKeys(listRef);

  const load = useCallback(() => {
    const c = new AbortController();
    setError(null);
    getNotebook(c.signal)
      .then((l) => setList(l))
      .catch((e) => !c.signal.aborted && setError(plainError(e)));
    return () => c.abort();
  }, []);
  useEffect(() => {
    if (owner) return load();
  }, [owner, load]);

  const all = useMemo(() => list?.notes ?? [], [list]);
  const counts = useMemo(() => {
    const out: Record<string, number> = {};
    for (const n of all) if (!source || n.source === source) out[n.status] = (out[n.status] ?? 0) + 1;
    return out;
  }, [all, source]);
  const notes = useMemo(() => all.filter((n) => (!status || n.status === status) && (!source || n.source === source)), [all, status, source]);
  const current = notes.find((n) => n.id === picked) ?? notes[0] ?? null;
  const filtered = !!(status || source);

  function replace(note: NotebookNote) {
    setList((l) => l && { ...l, notes: l.notes.map((x) => (x.id === note.id ? note : x)) });
  }

  if (state.status === "signed-in" && !owner) {
    return (
      <div className="flex min-h-0 flex-1 flex-col bg-bg">
        <Toolbar pin="Notes" heading title="Notes" />
        <AdminSectionTabs />
        <div className="mx-auto w-full max-w-[1360px] px-4 py-4 sm:px-6">
          <p className="rounded-[14px] border border-border/70 bg-bg/95 p-5 text-[13px] text-muted shadow-xs" data-testid="notes-owner-only">
            Notes is open to the owner only.
          </p>
        </div>
      </div>
    );
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg">
      <Toolbar
        pin="Notes"
        heading
        title={
          <>
            Notes
            {list && <>{" "}<span className="ml-1 text-[13px] font-normal tracking-normal num text-faint">{list.total}</span></>}
          </>
        }
        actions={
          <button type="button" onClick={() => setAdding(true)} className="inline-flex h-8 items-center rounded-md px-2.5 text-[13px] font-medium hover:bg-hover cursor-pointer">
            Add a note
          </button>
        }
      />
      <AdminSectionTabs />
      <PageIntro path="/notes" className="mx-auto w-full max-w-[1360px] px-4 sm:px-6" />
      <div className="mx-auto flex min-h-0 w-full max-w-[1360px] flex-1 flex-col gap-3 px-4 py-4 sm:px-6">
        {adding && (
          <AddNote
            onCancel={() => setAdding(false)}
            onAdded={(n) => {
              setList((l) => l && { notes: [n, ...l.notes], total: l.total + 1 });
              setStatus("");
              setSource("");
              setPicked(n.id);
              setAdding(false);
            }}
          />
        )}
        {!error && (
          <div className="flex flex-wrap items-center gap-1.5 rounded-[14px] border border-border/70 bg-bg/95 px-4 py-2.5 shadow-xs" data-testid="notes-filters">
            <div className="mr-2 flex gap-0.5 max-sm:-mx-1 max-sm:mr-0 max-sm:w-[calc(100%+8px)] max-sm:overflow-x-auto max-sm:px-1" role="tablist" aria-label="Status">
              {[["", "All", Object.values(counts).reduce((a, b) => a + b, 0)] as const, ...STATUSES.map((s) => [s, STATUS_WORDS[s], counts[s] ?? 0] as const)].map(([value, label, n]) => (
                <button
                  key={value || "all"}
                  type="button"
                  role="tab"
                  aria-selected={status === value}
                  onClick={() => setStatus(value)}
                  className={cn("inline-flex h-7 shrink-0 items-center gap-1.5 whitespace-nowrap rounded-md px-2.5 text-[12px] cursor-pointer", status === value ? "bg-nav-on font-medium text-fg" : "text-muted hover:bg-hover hover:text-fg")}
                >
                  {label}
                  {list && <span className="num text-faint">{n}</span>}
                </button>
              ))}
            </div>
            <label className="sr-only" htmlFor="notes-source">
              Source
            </label>
            <select id="notes-source" value={source} onChange={(e) => setSource(e.target.value)} className={SELECT}>
              <option value="">Every source</option>
              {(Object.keys(SOURCE_WORDS) as NotebookNote["source"][]).map((s) => (
                <option key={s} value={s}>
                  {SOURCE_WORDS[s]}
                </option>
              ))}
            </select>
            {filtered && (
              <button
                type="button"
                onClick={() => {
                  setStatus("");
                  setSource("");
                }}
                className="ml-auto cursor-pointer text-[12px] text-muted hover:text-fg hover:underline"
              >
                Clear filters
              </button>
            )}
          </div>
        )}
        {error ? (
          <div className="rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs">
            <LoadProblem message={error} onRetry={load} />
          </div>
        ) : !list ? (
          <Pending page label="Reading the notebook" testId="notes-pending" />
        ) : notes.length === 0 ? (
          <div className="flex flex-1 flex-col items-center justify-center rounded-[14px] border border-border/70 bg-bg/95 px-6 py-16 text-center shadow-xs" data-testid="notes-empty">
            <p className="text-[13px] font-medium">{filtered ? "No notes match these filters." : "No notes yet."}</p>
            <p className="mt-1 max-w-[320px] text-[12px] leading-[18px] text-muted">{filtered ? "Clear the filters to see every note." : "Add one with Add a note."}</p>
          </div>
        ) : (
          <div className="flex min-h-[420px] flex-1 overflow-hidden rounded-[14px] border border-border/70 bg-bg/95 shadow-xs">
            <ul ref={listRef} className="min-w-0 flex-1 divide-y divide-border/70 overflow-y-auto lg:max-w-[440px] lg:border-r lg:border-border" data-testid="notes-list">
              {notes.map((n) => (
                <Row key={n.id} n={n} on={current?.id === n.id} onPick={() => setPicked(n.id)}>
                  {!isDesktop && current?.id === n.id && <Detail n={n} onChecked={replace} />}
                </Row>
              ))}
            </ul>
            {isDesktop && <div className="hidden min-w-0 flex-1 overflow-y-auto lg:block">{current && <Detail n={current} onChecked={replace} />}</div>}
          </div>
        )}
      </div>
    </div>
  );
}
