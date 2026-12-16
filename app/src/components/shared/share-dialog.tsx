"use client";
// Share an item: add colleagues as viewer, commenter or editor, see who has it, set what anyone
// at Petra with the link may do, and copy the link. What came from data is shown to each
// person only as their own access allows.
import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { getAutopilotColleagues } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { Check, ChevronDown, Copy, Lock, Users, X } from "@/lib/icons";
import { grantSharedItem, patchSharedItem, revokeSharedItem, type LinkAccess, type SharedItem } from "@/lib/shared/api";
import type { ViewAsPeople } from "@/lib/types";
import { Avatar } from "./person";

type Person = NonNullable<ViewAsPeople["people"]>[number];
type Role = "view" | "comment" | "edit";
const ROLE_LABEL: Record<Role, string> = { view: "Viewer", comment: "Commenter", edit: "Editor" };
const LINK_LABEL: Record<LinkAccess, string> = { off: "Only people with access", view: "Anyone at Petra", comment: "Anyone at Petra", edit: "Anyone at Petra" };
const LINK_HELP: Record<LinkAccess, string> = {
  off: "Only the people added above can open it with the link.",
  view: "Anyone at Petra with the link can view.",
  comment: "Anyone at Petra with the link can comment.",
  edit: "Anyone at Petra with the link can edit.",
};

function RoleSelect({ value, onChange, disabled, label, remove }: { value: Role; onChange: (r: Role) => void; disabled?: boolean; label: string; remove?: () => void }) {
  return (
    <span className="relative inline-flex items-center">
      <select
        aria-label={label}
        value={value}
        disabled={disabled}
        onChange={(e) => (e.target.value === "remove" ? remove?.() : onChange(e.target.value as Role))}
        className="h-8 cursor-pointer appearance-none rounded-md bg-transparent pl-2.5 pr-7 text-[13px] text-muted hover:bg-hover hover:text-fg focus:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 disabled:cursor-default"
      >
        {(Object.keys(ROLE_LABEL) as Role[]).map((r) => (
          <option key={r} value={r}>
            {ROLE_LABEL[r]}
          </option>
        ))}
        {remove && <option value="remove">Remove access</option>}
      </select>
      <ChevronDown className="pointer-events-none absolute right-2 size-3.5 text-faint" aria-hidden />
    </span>
  );
}

export function SharedShareDialog({ item, onChange, onClose }: { item: SharedItem; onChange: (i: SharedItem) => void; onClose: () => void }) {
  const [people, setPeople] = useState<Person[]>([]);
  const [query, setQuery] = useState("");
  const [picked, setPicked] = useState<Person | null>(null);
  const [role, setRole] = useState<Role>("edit");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const owner = item.role === "owner";
  useEffect(() => {
    const ctl = new AbortController();
    getAutopilotColleagues(ctl.signal).then((p) => setPeople(p.people ?? []), (e) => !ctl.signal.aborted && setError(plainError(e)));
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    input.current?.focus();
    return () => {
      ctl.abort();
      window.removeEventListener("keydown", onKey);
    };
  }, [onClose]);
  const has = useMemo(() => new Set(item.access.map((a) => a.key.toLowerCase())), [item.access]);
  const matches = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q || picked) return [];
    return people.filter((p) => !has.has(p.key.toLowerCase()) && (p.name.toLowerCase().includes(q) || (p.email ?? "").toLowerCase().includes(q)));
  }, [people, query, picked, has]);
  const run = async (fn: () => Promise<SharedItem>) => {
    setBusy(true);
    setError(null);
    try {
      onChange(await fn());
      return true;
    } catch (e) {
      setError(plainError(e));
      return false;
    } finally {
      setBusy(false);
    }
  };
  const add = async () => {
    if (!picked) return;
    if (await run(() => grantSharedItem(item.id, picked.key, role))) {
      setPicked(null);
      setQuery("");
    }
  };
  const link = typeof window === "undefined" ? item.url : `${window.location.origin}${item.url}`;
  const copy = () =>
    void navigator.clipboard?.writeText(link).then(() => {
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    });

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-start justify-center bg-black/20 px-4 pt-[14vh]" onMouseDown={onClose}>
      <div
        role="dialog"
        aria-modal="true"
        aria-labelledby="shared-share-title"
        data-testid="shared-share-dialog"
        onMouseDown={(e) => e.stopPropagation()}
        className="w-full max-w-[480px] rounded-xl border border-border bg-bg shadow-pop"
      >
        <div className="flex items-center justify-between px-5 pt-4">
          <h2 id="shared-share-title" className="min-w-0 truncate text-[15px] font-semibold text-fg">
            Share “{item.title}”
          </h2>
          <button type="button" onClick={onClose} aria-label="Close" className="-mr-2 flex size-8 items-center justify-center rounded-md text-muted hover:bg-hover hover:text-fg">
            <X className="size-4" aria-hidden />
          </button>
        </div>

        <div className="px-5 pt-3">
          {owner && (
            <div className="relative">
              <div className="flex items-center gap-2 rounded-lg border border-border bg-surface/80 py-0.5 pl-2.5 pr-0.5 focus-within:border-border-strong focus-within:bg-surface focus-within:ring-2 focus-within:ring-fg/10">
                {picked ? (
                  <span className="flex min-w-0 flex-1 items-center gap-2 py-1">
                    <Avatar name={picked.name} size={22} />
                    <span className="truncate text-[13.5px] text-fg">{picked.name}</span>
                    <button type="button" aria-label="Clear" onClick={() => (setPicked(null), setQuery(""))} className="text-faint hover:text-fg">
                      <X className="size-3.5" aria-hidden />
                    </button>
                  </span>
                ) : (
                  <input
                    ref={input}
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="Add people by name or email"
                    data-testid="shared-share-search"
                    className="h-8 min-w-0 flex-1 bg-transparent text-[13px] text-fg outline-none placeholder:text-faint"
                  />
                )}
                <RoleSelect value={role} onChange={setRole} label="Role for the person you add" />
                <button
                  type="button"
                  disabled={!picked || busy}
                  onClick={() => void add()}
                  data-testid="shared-share-add"
                  className="h-7 rounded-md bg-accent px-3 text-[12.5px] font-medium text-accent-fg disabled:bg-surface-2 disabled:text-faint"
                >
                  Share
                </button>
              </div>
              {matches.length > 0 && (
                <ul className="absolute inset-x-0 top-full z-10 mt-1 max-h-60 overflow-y-auto rounded-lg border border-border bg-bg p-1 shadow-[0_12px_32px_-8px_rgb(0_0_0/0.22)]" role="listbox" aria-label="Colleagues">
                  {matches.map((p) => (
                    <li key={p.key}>
                      <button
                        type="button"
                        role="option"
                        aria-selected={false}
                        data-testid={`shared-share-person-${p.key}`}
                        onClick={() => setPicked(p)}
                        className="flex w-full items-center gap-2.5 rounded-md px-2.5 py-1.5 text-left hover:bg-hover"
                      >
                        <Avatar name={p.name} size={26} />
                        <span className="min-w-0">
                          <span className="block truncate text-[13px] text-fg">{p.name}</span>
                          {p.email && <span className="block truncate text-[12px] text-muted">{p.email}</span>}
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          <p className="mt-4 mb-1 text-[12px] font-medium text-muted">People with access</p>
          <ul className="-mx-2" data-testid="shared-share-access">
            <li className="flex items-center gap-2.5 rounded-lg px-2 py-1.5">
              <Avatar name={item.owner_name ?? ""} size={24} />
              <span className="min-w-0 flex-1 truncate text-[13px] text-fg">{item.owner_name}</span>
              <span className="pr-2.5 text-[12.5px] text-faint">Owner</span>
            </li>
            {item.access.map((a) => (
              <li key={a.key} className="flex items-center gap-2.5 rounded-lg px-2 py-1.5">
                <Avatar name={a.name} size={24} />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-[13px] text-fg">
                    {a.name}
                    {a.email && <span className="ml-1.5 text-[12px] text-faint">{a.email}</span>}
                  </span>
                </span>
                {owner ? (
                  <RoleSelect
                    value={a.role as Role}
                    disabled={busy}
                    label={`${a.name}'s access`}
                    onChange={(r) => void run(() => grantSharedItem(item.id, a.key, r))}
                    remove={() => void run(() => revokeSharedItem(item.id, a.key))}
                  />
                ) : (
                  <span className="pr-2.5 text-[13px] text-faint">{ROLE_LABEL[a.role as Role]}</span>
                )}
              </li>
            ))}
          </ul>

          <p className="mt-3 mb-1 text-[12px] font-medium text-muted">Link</p>
          <div className="-mx-2 flex items-center gap-2.5 rounded-lg px-2 py-1.5">
            <span className="flex size-6 shrink-0 items-center justify-center text-faint">
              {item.link_access === "off" ? <Lock className="size-3.5" aria-hidden /> : <Users className="size-3.5" aria-hidden />}
            </span>
            <span className="min-w-0 flex-1">
              <span className="relative inline-flex items-center">
                <select
                  aria-label="Who the link opens for"
                  value={item.link_access === "off" ? "off" : "on"}
                  disabled={busy || !owner}
                  onChange={(e) => void run(() => patchSharedItem(item.id, { link_access: e.target.value === "off" ? "off" : "view" }))}
                  data-testid="shared-share-link-access"
                  className="cursor-pointer appearance-none rounded bg-transparent pr-5 text-[13px] text-fg focus:outline-none disabled:cursor-default"
                >
                  <option value="off">{LINK_LABEL.off}</option>
                  <option value="on">Anyone at Petra</option>
                </select>
                {owner && <ChevronDown className="pointer-events-none absolute right-0 size-3.5 text-faint" aria-hidden />}
              </span>
              <span className="block text-[12px] text-muted">{LINK_HELP[(item.link_access ?? "off") as LinkAccess]}</span>
            </span>
            {item.link_access !== "off" && owner && (
              <RoleSelect value={item.link_access as Role} label="What anyone with the link may do" disabled={busy} onChange={(r) => void run(() => patchSharedItem(item.id, { link_access: r }))} />
            )}
          </div>

          <p className="mt-2 text-[12px] leading-relaxed text-faint">
            Figures and rows are checked against each person&apos;s own access when they open it. What they can&apos;t see stays hidden, and they&apos;re told why.
          </p>
          {error && (
            <p role="alert" className="mt-3 rounded-md bg-late/10 px-3 py-2 text-[12.5px] text-late">
              {error}
            </p>
          )}
        </div>

        <div className="mt-3 flex items-center justify-between border-t border-border/55 px-5 py-3">
          <button
            type="button"
            onClick={copy}
            data-testid="shared-share-copy-link"
            className="inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-[12.5px] text-muted hover:bg-hover hover:text-fg"
          >
            {copied ? <Check className="size-3.5 text-ok" aria-hidden /> : <Copy className="size-3.5" aria-hidden />}
            {copied ? "Link copied" : "Copy link"}
          </button>
          <button type="button" onClick={onClose} className="h-7 rounded-md bg-accent px-3 text-[12.5px] font-medium text-accent-fg hover:brightness-[1.06]">
            Done
          </button>
        </div>
      </div>
    </div>,
    document.body,
  );
}
