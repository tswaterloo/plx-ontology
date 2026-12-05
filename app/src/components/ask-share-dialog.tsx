"use client";

import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { Button } from "@/components/ui/button";
import {
  getAskChatShares,
  getAutopilotColleagues,
  revokeAskChatShare,
  shareAskChat,
  type AskThreadShareItem,
} from "@/lib/api";
import { cn } from "@/lib/cn";
import { ApiError, plainError } from "@/lib/errors";
import { Check, Loader2, Search, Send, Trash2, Users, X } from "@/lib/icons";
import type { ViewAsPeople } from "@/lib/types";

type ColleaguePerson = NonNullable<ViewAsPeople["people"]>[number];

/** What went wrong with a share, in words that fit sharing: the server's own code where it
 * has one (still answering, colleague not found, paused), else the plain sentence. */
export function shareError(err: unknown): string {
  if (err instanceof ApiError && err.code === "not_found") {
    return "Only a conversation you asked, with a finished answer, can be shared. Open it from your chats and try again.";
  }
  return plainError(err);
}

export function AskShareDialog({
  conversationId,
  title,
  onClose,
}: {
  conversationId: string;
  title: string;
  onClose: () => void;
}) {
  const [mounted, setMounted] = useState(false);
  const [colleagues, setColleagues] = useState<ColleaguePerson[]>([]);
  const [shares, setShares] = useState<AskThreadShareItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [query, setQuery] = useState("");
  const [selectedKey, setSelectedKey] = useState("");
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [revokingKey, setRevokingKey] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => setMounted(true), []);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  useEffect(() => {
    const ctrl = new AbortController();
    setLoading(true);
    setError(null);
    Promise.allSettled([
      getAutopilotColleagues(ctrl.signal),
      getAskChatShares(conversationId, ctrl.signal),
    ]).then(([colResult, shResult]) => {
      if (ctrl.signal.aborted) return;
      const errs: string[] = [];
      if (colResult.status === "fulfilled") {
        setColleagues(colResult.value.people ?? []);
      } else {
        setColleagues([]);
        errs.push(plainError(colResult.reason));
      }
      if (shResult.status === "fulfilled") {
        setShares(shResult.value.shares ?? []);
      } else {
        setShares([]);
        errs.push(shareError(shResult.reason));
      }
      if (errs.length > 0) setError(errs[0]);
      setLoading(false);
    });
    return () => ctrl.abort();
  }, [conversationId]);

  const sharedKeys = useMemo(
    () => new Set(shares.map((s) => s.recipient_key.toLowerCase())),
    [shares],
  );

  const { filteredColleagues, totalMatching } = useMemo(() => {
    const q = query.trim().toLowerCase();
    const list = colleagues.filter((p) => {
      if (!q) return true;
      return (
        p.name.toLowerCase().includes(q) ||
        (p.email ?? "").toLowerCase().includes(q) ||
        (p.department ?? "").toLowerCase().includes(q)
      );
    });
    return { filteredColleagues: list.slice(0, 12), totalMatching: list.length };
  }, [colleagues, query]);

  async function handleShare(e: React.FormEvent) {
    e.preventDefault();
    if (!selectedKey || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const res = await shareAskChat(conversationId, {
        to: selectedKey,
        note: note.trim() || null,
      });
      setShares(res.shares ?? []);
      setSelectedKey("");
      setNote("");
    } catch (err) {
      setError(shareError(err));
    } finally {
      setSubmitting(false);
    }
  }

  async function handleRevoke(recipientKey: string) {
    setRevokingKey(recipientKey);
    setError(null);
    try {
      const res = await revokeAskChatShare(conversationId, recipientKey);
      setShares(res.shares ?? []);
    } catch (err) {
      setError(plainError(err));
    } finally {
      setRevokingKey(null);
    }
  }

  if (!mounted) return null;

  const dialog = (
    <div data-dir="w" className="contents">
      <div
        className="fixed inset-0 z-50 flex items-center justify-center bg-[var(--w-scrim)] p-4 backdrop-blur-xs"
        role="presentation"
        onClick={(e) => {
          if (e.target === e.currentTarget) onClose();
        }}
      >
        <div
          role="dialog"
          aria-modal="true"
          aria-labelledby="ask-share-title"
          data-testid="ask-share-dialog"
          className="glass plx-panel-animate w-full max-w-[460px] rounded-[16px] border border-border/80 bg-bg/95 shadow-[var(--w-shadow-2)]"
        >
          <div className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-muted">
                <Users className="size-3.5" aria-hidden />
                <span>Share with colleague</span>
              </div>
              <h3
                id="ask-share-title"
                title={title}
                className="line-clamp-2 break-words text-[14.5px] leading-5 font-semibold tracking-[-0.01em] text-fg"
              >
                {title}
              </h3>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close share dialog"
              className="flex size-7 shrink-0 cursor-pointer items-center justify-center rounded-md text-muted transition-colors hover:bg-hover hover:text-fg"
            >
              <X className="size-4" aria-hidden />
            </button>
          </div>

          <div className="space-y-4 p-5">
            <p className="rounded-lg border border-border bg-surface/70 px-3 py-2 text-[12px] leading-relaxed text-muted">
              Each colleague only sees turns backed by records they have access to.
            </p>

            {loading ? (
              <div className="flex items-center justify-center gap-2 py-6 text-[12.5px] text-muted">
                <Loader2 className="size-4 animate-spin" aria-hidden />
                <span>Loading colleagues...</span>
              </div>
            ) : (
              <form onSubmit={handleShare} className="space-y-3.5">
                <div className="space-y-1.5">
                  <label htmlFor="ask-share-search" className="block text-[12px] font-medium text-muted">
                    Choose a colleague
                  </label>
                  <div className="flex h-9 items-center gap-2 rounded-md border border-border-strong bg-bg px-2.5 focus-within:border-accent/60">
                    <Search className="size-3.5 shrink-0 text-faint" aria-hidden />
                    <input
                      id="ask-share-search"
                      type="text"
                      value={query}
                      onChange={(e) => setQuery(e.target.value)}
                      placeholder="Filter by name or email"
                      data-testid="ask-share-colleague-search"
                      className="min-w-0 flex-1 bg-transparent text-[13px] text-fg outline-none placeholder:text-faint"
                    />
                  </div>
                  <div
                    className="max-h-36 space-y-1 overflow-y-auto rounded-md border border-border bg-bg/70 p-1.5"
                    role="listbox"
                    aria-label="Colleagues"
                  >
                    {filteredColleagues.length === 0 ? (
                      <p className="px-2 py-2 text-[12px] text-muted">No matching colleagues found.</p>
                    ) : (
                      filteredColleagues.map((p) => {
                        const isSelected = selectedKey === p.key;
                        const alreadyShared = sharedKeys.has(p.key.toLowerCase());
                        return (
                          <button
                            key={p.key}
                            type="button"
                            role="option"
                            aria-selected={isSelected}
                            onClick={() => setSelectedKey(p.key)}
                            data-testid={`ask-share-colleague-${p.key}`}
                            className={cn(
                              "flex w-full cursor-pointer items-center justify-between gap-2 rounded px-2 py-1.5 text-left text-[12.5px] transition-colors",
                              isSelected
                                ? "bg-surface-2 font-medium text-fg"
                                : "text-muted hover:bg-hover hover:text-fg",
                            )}
                          >
                            <span className="min-w-0 truncate">
                              <span className="text-fg">{p.name}</span>
                              {p.email && <span className="ml-1.5 text-[11.5px] text-faint">{p.email}</span>}
                            </span>
                            <span className="flex shrink-0 items-center gap-1 text-[11px] text-faint">
                              {alreadyShared && <span>Shared</span>}
                              {isSelected && <Check className="size-3.5 text-fg" aria-hidden />}
                            </span>
                          </button>
                        );
                      })
                    )}
                  </div>
                  {totalMatching > filteredColleagues.length && (
                    <p className="text-[11.5px] text-faint" data-testid="ask-share-colleague-count">
                      Showing {filteredColleagues.length} of {totalMatching}; type to filter
                    </p>
                  )}
                </div>

                <div className="space-y-1.5">
                  <label htmlFor="ask-share-note" className="block text-[12px] font-medium text-muted">
                    Optional note
                  </label>
                  <input
                    id="ask-share-note"
                    type="text"
                    value={note}
                    maxLength={300}
                    onChange={(e) => setNote(e.target.value)}
                    placeholder="Add context for your colleague"
                    data-testid="ask-share-note-input"
                    className="h-9 w-full rounded-md border border-border-strong bg-bg px-3 text-[13px] text-fg placeholder:text-faint focus:border-accent/60 focus:outline-none"
                  />
                </div>

                {error && (
                  <p role="alert" data-testid="ask-share-error" className="rounded-md border border-late/40 bg-late/10 px-3 py-2 text-[12.5px] text-late">
                    {error}
                  </p>
                )}

                <div className="flex items-center justify-end gap-2">
                  <Button type="button" variant="secondary" size="sm" onClick={onClose}>
                    Close
                  </Button>
                  <Button
                    type="submit"
                    variant="primary"
                    size="sm"
                    disabled={!selectedKey || submitting}
                    data-testid="ask-share-submit"
                  >
                    {submitting ? (
                      <>
                        <Loader2 className="size-3.5 animate-spin" aria-hidden />
                        <span>Sharing...</span>
                      </>
                    ) : (
                      <>
                        <Send className="size-3.5" aria-hidden />
                        <span>Share chat</span>
                      </>
                    )}
                  </Button>
                </div>
              </form>
            )}

            {shares.length > 0 && (
              <div className="space-y-2 border-t border-border pt-3.5" data-testid="ask-share-recipients">
                <p className="text-[11.5px] font-semibold uppercase tracking-[0.04em] text-faint">
                  Shared with ({shares.length})
                </p>
                <ul className="space-y-1.5">
                  {shares.map((s) => (
                    <li
                      key={s.id}
                      className="flex items-center justify-between gap-2 rounded-lg border border-border bg-surface/60 px-2.5 py-2 text-[12.5px]"
                    >
                      <div className="min-w-0">
                        <p className="truncate font-medium text-fg">{s.recipient_name}</p>
                        {s.note && <p className="truncate text-[11.5px] text-muted">{s.note}</p>}
                      </div>
                      <button
                        type="button"
                        onClick={() => void handleRevoke(s.recipient_key)}
                        disabled={revokingKey === s.recipient_key}
                        data-testid={`ask-share-revoke-${s.recipient_key}`}
                        className="inline-flex h-7 shrink-0 cursor-pointer items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-late transition-colors hover:bg-hover disabled:opacity-50"
                      >
                        <Trash2 className="size-3" aria-hidden />
                        <span>Revoke</span>
                      </button>
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );

  return createPortal(dialog, document.body);
}
