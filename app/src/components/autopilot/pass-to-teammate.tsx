"use client";

import { Check, Search, Users, X } from "@/lib/icons";
import { useEffect, useMemo, useRef, useState } from "react";
import { getAutopilotColleagues, handAutopilotItem, invalidateAssistCaches } from "@/lib/api";
import { plainError } from "@/lib/errors";

type Colleague = { key: string; name: string };

/** Displays who passed an Assist item to you (with their note) or whom you passed it to. */
export function HandedBanner({
  handedFrom,
  handedTo,
}: {
  handedFrom?: string | null;
  handedTo?: string | null;
}) {
  const from = (handedFrom ?? "").trim();
  const to = (handedTo ?? "").trim();
  if (!from && !to) return null;
  return (
    <div
      data-testid="item-handed-banner"
      className="flex flex-wrap items-center gap-2 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-well)] px-3.5 py-2 text-[13px] leading-[18px] text-[var(--w-ink-2)]"
    >
      <Users className="size-3.5 shrink-0 text-[var(--w-accent)]" aria-hidden />
      {from ? (
        <span>
          <span className="font-semibold text-[var(--w-ink)]">Passed to you by </span>
          {from}
        </span>
      ) : (
        <span>
          <span className="font-semibold text-[var(--w-ink)]">Passed to </span>
          {to}
        </span>
      )}
    </div>
  );
}

/** Inline "Pass to..." teammate picker for handing any Assist item to a colleague with an optional note.
 *  Loads /api/autopilot/colleagues lazily on first open (0 bytes until clicked). */
export function PassToTeammate({
  itemId,
  readOnly = false,
  readOnlyTip,
  onPassed,
  onTell,
}: {
  itemId: string;
  readOnly?: boolean;
  readOnlyTip?: string;
  onPassed?: (toName: string, note: string) => void;
  onTell?: (text: string) => void;
}) {
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [sending, setSending] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [people, setPeople] = useState<Colleague[] | null>(null);
  const [query, setQuery] = useState("");
  const [note, setNote] = useState("");
  const rootRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setOpen(false);
    setQuery("");
    setNote("");
    setError(null);
  }, [itemId]);

  useEffect(() => {
    if (!open) return;
    const onDocDown = (e: MouseEvent) => {
      if (rootRef.current && !rootRef.current.contains(e.target as Node)) {
        setOpen(false);
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDocDown);
    window.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDocDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  const toggleOpen = async () => {
    if (readOnly) return;
    const next = !open;
    setOpen(next);
    setError(null);
    if (next && people === null && !loading) {
      setLoading(true);
      try {
        const res = await getAutopilotColleagues();
        setPeople(res.people ?? []);
      } catch (e) {
        setError(plainError(e));
      } finally {
        setLoading(false);
      }
    }
  };

  const filtered = useMemo(() => {
    const list = people ?? [];
    const q = query.trim().toLowerCase();
    if (!q) return list;
    return list.filter((p) => p.name.toLowerCase().includes(q));
  }, [people, query]);

  const handTo = async (person: Colleague) => {
    if (sending) return;
    setSending(person.key);
    setError(null);
    const trimmedNote = note.trim();
    try {
      await handAutopilotItem(itemId, person.key, trimmedNote || undefined);
      invalidateAssistCaches();
      setOpen(false);
      setNote("");
      setQuery("");
      onPassed?.(person.name, trimmedNote);
      onTell?.(trimmedNote ? `Passed to ${person.name}: "${trimmedNote}"` : `Passed to ${person.name}`);
    } catch (e) {
      setError(plainError(e));
    } finally {
      setSending(null);
    }
  };

  return (
    <div ref={rootRef} className="relative inline-block">
      <button
        type="button"
        className="btn btn-quiet inline-flex items-center gap-1"
        disabled={readOnly}
        title={readOnlyTip || "Pass this item to a colleague"}
        onClick={() => void toggleOpen()}
        aria-expanded={open}
        data-testid="item-pass-btn"
      >
        <Users className="size-3.5" aria-hidden />
        <span>Pass to</span>
      </button>
      {open && (
        <div
          role="dialog"
          aria-label="Pass item to a colleague"
          data-testid="item-pass-popover"
          className="absolute bottom-full left-0 z-30 mb-2 w-[280px] rounded-[12px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] p-3 shadow-[var(--w-shadow-2)]"
        >
          <div className="flex items-center justify-between gap-2 pb-2">
            <span className="text-[13px] font-semibold text-[var(--w-ink)]">Pass to a colleague</span>
            <button
              type="button"
              aria-label="Close"
              onClick={() => setOpen(false)}
              className="rounded p-0.5 text-[var(--w-ink-3)] hover:bg-[var(--w-hover)] hover:text-[var(--w-ink)]"
            >
              <X className="size-3.5" />
            </button>
          </div>
          <input
            type="text"
            value={note}
            onChange={(e) => setNote(e.target.value)}
            placeholder="Optional note (e.g. confirm ETA)"
            maxLength={500}
            data-testid="item-pass-note"
            className="mb-2 w-full rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 py-1.5 text-[13px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
          />
          <label className="mb-2 flex items-center gap-1.5 rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 py-1 text-[13px]">
            <Search className="size-3.5 shrink-0 text-[var(--w-ink-3)]" aria-hidden />
            <input
              type="text"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Find a teammate"
              data-testid="item-pass-search"
              className="w-full bg-transparent text-[13px] text-[var(--w-ink)] outline-none"
            />
          </label>
          {error && (
            <p role="alert" className="mb-2 rounded-[8px] bg-[var(--w-red-tint)] px-2.5 py-1.5 text-[12.5px] text-[var(--w-red)]">
              {error}
            </p>
          )}
          <div className="max-h-[180px] overflow-y-auto">
            {loading ? (
              <p className="py-3 text-center text-[12.5px] text-[var(--w-ink-3)]">Loading teammates</p>
            ) : filtered.length === 0 ? (
              <p className="py-3 text-center text-[12.5px] text-[var(--w-ink-3)]">No matching teammates</p>
            ) : (
              <ul className="space-y-0.5">
                {filtered.map((person) => (
                  <li key={person.key}>
                    <button
                      type="button"
                      disabled={Boolean(sending)}
                      onClick={() => void handTo(person)}
                      data-testid={`item-pass-person-${person.key}`}
                      className="flex w-full items-center justify-between rounded-[8px] px-2.5 py-1.5 text-left text-[13px] text-[var(--w-ink)] transition-colors hover:bg-[var(--w-hover)] disabled:opacity-50"
                    >
                      <span className="truncate">{person.name}</span>
                      {sending === person.key ? (
                        <span className="text-[11.5px] text-[var(--w-ink-3)]">Passing</span>
                      ) : (
                        <Check className="size-3.5 opacity-0 group-hover:opacity-100" aria-hidden />
                      )}
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
          <p className="mt-2 border-t border-[var(--w-line)] pt-1.5 text-[11.5px] text-[var(--w-ink-3)]">
            Only visible if they already have access to this record.
          </p>
        </div>
      )}
    </div>
  );
}
