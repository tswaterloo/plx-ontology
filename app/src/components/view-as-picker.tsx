"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { Search, X } from "@/lib/icons";
import { useEffect, useMemo, useState } from "react";
import { getViewAsPeople } from "@/lib/api";
import { plainError } from "@/lib/errors";
import type { ViewAsPeople } from "@/lib/types";
import { switchTo } from "./view-as";

type ViewAsPersonRow = NonNullable<ViewAsPeople["people"]>[number] & {
  email?: string | null;
  department?: string | null;
  role?: string | null;
  title?: string | null;
  team?: string | null;
};

function cleanPickerName(raw: string): string {
  return raw
    .replace(/\s*\([^)]*@[^)]*\)\s*/g, " ")
    .replace(/\s*<[^>]*@[^>]*>\s*/g, " ")
    .replace(/\s+/g, " ")
    .trim() || raw;
}

function extractEmail(p: ViewAsPersonRow): string {
  if (p.email && p.email.trim()) return p.email.trim();
  const m = /([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})/.exec(p.name);
  return m ? m[1] : "";
}

function extractRoleDept(p: ViewAsPersonRow): string {
  const parts = [p.department || p.team, p.role || p.title]
    .map((s) => (s ?? "").trim())
    .filter(Boolean);
  const seen = new Set<string>();
  return parts.filter((s) => {
    const k = s.toLowerCase();
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  }).join(" · ");
}

/** The owner's picker: everyone who may be viewed, filtered as you type. */
export default function ViewAsPicker({ open, onOpenChange }: { open: boolean; onOpenChange: (o: boolean) => void }) {
  const [list, setList] = useState<ViewAsPeople | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [q, setQ] = useState("");
  useEffect(() => {
    if (!open) {
      setQ("");
      return;
    }
    const c = new AbortController();
    setError(null);
    getViewAsPeople(c.signal).then(setList, (e) => !c.signal.aborted && setError(plainError(e)));
    return () => c.abort();
  }, [open]);
  const allPeople = useMemo<ViewAsPersonRow[]>(
    () =>
      [...((list?.people ?? []) as ViewAsPersonRow[])].sort((a, b) =>
        cleanPickerName(a.name).localeCompare(cleanPickerName(b.name)),
      ),
    [list?.people],
  );
  const query = q.trim().toLowerCase();
  const people = useMemo(
    () =>
      query
        ? allPeople.filter((p) => {
            const email = extractEmail(p).toLowerCase();
            const roleDept = extractRoleDept(p).toLowerCase();
            return (
              p.name.toLowerCase().includes(query) ||
              cleanPickerName(p.name).toLowerCase().includes(query) ||
              email.includes(query) ||
              roleDept.includes(query)
            );
          })
        : allPeople,
    [allPeople, query],
  );
  return (
    <Dialog.Root open={open} onOpenChange={onOpenChange}>
      <Dialog.Portal container={typeof document !== "undefined" ? document.body : undefined}>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[rgba(15,23,42,0.28)] backdrop-blur-[2px] animate-fade-in" />
        <Dialog.Content
          data-dir="w"
          className="fixed top-1/2 left-1/2 z-50 flex max-h-[min(560px,calc(100dvh-32px))] w-[min(480px,calc(100vw-24px))] -translate-x-1/2 -translate-y-1/2 flex-col overflow-hidden rounded-[16px] border border-border-strong bg-raised/95 shadow-pop backdrop-blur-md focus:outline-none"
          data-testid="view-as-picker"
        >
          <div className="relative z-10 flex shrink-0 items-start justify-between gap-3 border-b border-border bg-raised px-4 py-3">
            <div className="min-w-0">
              <Dialog.Title className="text-[15px] font-semibold">View as someone</Dialog.Title>
              <Dialog.Description className="mt-0.5 text-[12.5px] leading-4 text-muted">
                Their Home, alerts and drafts, exactly as they see them. Read only; each view is audited.
              </Dialog.Description>
            </div>
            <Dialog.Close
              aria-label="Close"
              title="Close (Esc)"
              className="flex size-8 shrink-0 items-center justify-center rounded-lg text-muted transition-colors hover:bg-hover hover:text-fg focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 cursor-pointer"
            >
              <X className="size-4" strokeWidth={2} aria-hidden />
            </Dialog.Close>
          </div>
          <label className="relative z-10 flex shrink-0 items-center gap-2 border-b border-border bg-raised px-4 py-2.5">
            <Search className="size-4 shrink-0 text-muted" aria-hidden />
            <input
              autoFocus
              value={q}
              onChange={(e) => setQ(e.target.value)}
              placeholder="Filter by name, email, or department"
              aria-label="Find a person"
              className="w-full bg-transparent text-[13.5px] outline-none"
            />
            {q && (
              <button
                type="button"
                aria-label="Clear search"
                onClick={() => setQ("")}
                className="flex size-6 shrink-0 items-center justify-center rounded-md text-muted hover:bg-hover hover:text-fg cursor-pointer"
              >
                <X className="size-3.5" aria-hidden />
              </button>
            )}
          </label>
          <ul className="relative z-0 max-h-[60vh] min-h-0 flex-1 overflow-y-auto overscroll-contain py-1.5">
            {error ? (
              <li className="px-4 py-3 text-[13px] text-muted">{error}</li>
            ) : !list ? (
              <li className="px-4 py-3 text-[13px] text-muted">Loading available people...</li>
            ) : !list.available ? (
              <li className="px-4 py-3 text-[13px] leading-5 text-muted">
                View as someone is unavailable on this server because the employee directory or people exclusion list is not loaded yet.
              </li>
            ) : allPeople.length === 0 ? (
              <li className="px-4 py-3 text-[13px] leading-5 text-muted">
                No team members are available to view as right now. Check that the employee directory and people exclusion list are loaded on this server.
              </li>
            ) : people.length === 0 ? (
              <li className="px-4 py-3 text-[13px] text-muted">No one matches &ldquo;{q.trim()}&rdquo;.</li>
            ) : (
              people.map((p) => {
                const label = cleanPickerName(p.name);
                const email = extractEmail(p);
                const roleDept = extractRoleDept(p);
                const subline = [roleDept, email].filter(Boolean).join(" · ");
                return (
                  <li key={p.key}>
                    <button
                      type="button"
                      onClick={() => {
                        onOpenChange(false);
                        switchTo({ key: p.key, name: label });
                      }}
                      className="flex w-full flex-col items-start gap-0.5 px-4 py-2 text-left text-[13.5px] hover:bg-hover cursor-pointer"
                    >
                      <span className="max-w-full truncate font-medium text-fg">{label}</span>
                      {subline && (
                        <span className="max-w-full truncate text-[12px] leading-4 text-muted" data-testid="view-as-subline">
                          {subline}
                        </span>
                      )}
                    </button>
                  </li>
                );
              })
            )}
          </ul>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
