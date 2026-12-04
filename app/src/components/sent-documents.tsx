"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { ExternalLink } from "@/lib/icons";
import { documentFiles } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { formatDateTime, formatPersonName, safeHref } from "@/lib/format";
import type { FileHit, FileList } from "@/lib/types";
import { fileDay, fileListNote, fileOpenHref, isInlineSignatureImage } from "@/components/files";

type Doc = FileHit & { to?: string[] | null; external_url?: string | null; external_label?: string | null };

/** "Sent 12 Nov 2026 by Maria Hernandez to lhardwick@mayfairclubs.com, ana@mayfairclubs.com": every recipient. */
export function sentLine(f: Pick<Doc, "at" | "sender" | "to">): string {
  const day = fileDay(f.at);
  const who = (f.sender ?? "").trim();
  const by = who ? formatPersonName(who) || who : "";
  const to = (f.to ?? []).filter(Boolean);
  const toText = to.length === 0 ? "" : to.length === 1 ? to[0] : to.join(", ");
  return ["Sent", day, by && `by ${by}`, toText && `to ${toText}`].filter(Boolean).join(" ");
}

/** The copy note of a record whose system has no web page (Sage 300): what is shown is a copy read from it. */
export function copyNote(system: string | null | undefined, asOf: string | null | undefined): string | null {
  if (!system) return null;
  const when = asOf ? formatDateTime(asOf) : "";
  return `${system} has no web page to open. This is a copy of the record as read from ${system}${when ? `, current as of ${when}` : ""}.`;
}

/** The documents one record went out or came in as: mail attachments whose text holds its number,
 * each opening as the file itself, in Outlook through your own copy of the mail, or here. */
export function SentDocuments({ handle, onPremSystem }: { handle: string; onPremSystem?: string | null }) {
  const [list, setList] = useState<FileList | null>(null);
  const [items, setItems] = useState<Doc[]>([]);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    setList(null);
    setItems([]);
    setError(null);
    if (!handle) return;
    const c = new AbortController();
    documentFiles(handle, "", 10, c.signal)
      .then((r) => {
        if (!r || !Array.isArray(r.items)) throw new Error("unreadable");
        setList(r);
        setItems(r.items as Doc[]);
      })
      .catch((e) => !c.signal.aborted && setError(e));
    return () => c.abort();
  }, [handle]);
  const more = () => {
    if (!list?.next || busy) return;
    setBusy(true);
    documentFiles(handle, list.next, 25)
      .then((r) => {
        if (!r || !Array.isArray(r.items)) throw new Error("unreadable");
        setItems((cur) => [...cur, ...(r.items as Doc[]).filter((i) => !cur.some((x) => x.handle === i.handle))]);
        setList(r);
      })
      .catch((e) => setError(e))
      .finally(() => setBusy(false));
  };
  const note = copyNote(onPremSystem, list?.as_of);
  const docs = items.filter((f) => !isInlineSignatureImage(f));
  const listNote = fileListNote(list);
  if (!onPremSystem && !error && list && docs.length === 0) return null;
  return (
    <section className="space-y-2 border-t border-border pt-4" data-testid="sent-documents" aria-labelledby="sent-documents-title">
      {note && (
        <p className="text-[12.5px] leading-5 text-muted" data-testid="source-copy-note">
          {note}
        </p>
      )}
      <h3 id="sent-documents-title" className="text-[13px] font-semibold text-fg">
        The document as sent
      </h3>
      {error ? (
        <p className="text-[12.5px] text-muted">{plainError(error)}</p>
      ) : !list ? (
        <p className="text-[12.5px] text-muted">Looking for the mail this record went out or came in on...</p>
      ) : docs.length === 0 ? (
        <p className="text-[12.5px] text-muted" data-testid="sent-documents-none">
          {list.searched_for
            ? `No mail attachment you can open holds ${list.searched_for}.`
            : "This record has no document number to look for in mail."}
        </p>
      ) : (
        <>
          <p className="text-[12px] leading-4 text-muted">
            Mail attachments whose text holds {list.searched_for}; the ones that also name the other party come first.
          </p>
          {listNote && <p className="text-[12.5px] text-muted">{listNote}</p>}
          <ul className="divide-y divide-border/60" data-testid="sent-documents-list">
            {docs.map((f) => {
              const fileHref = f.viewable && f.original !== "text_only" ? safeHref(f.file_url) : null;
              const outlookHref = safeHref(f.external_url);
              return (
                <li key={f.handle} className="space-y-1 py-2">
                  <Link href={fileOpenHref(f)} className="block truncate text-[13px] font-medium text-fg hover:underline">
                    {f.name}
                  </Link>
                  <p className="text-[12px] leading-4 text-muted">{sentLine(f)}</p>
                  <div className="flex flex-wrap items-center gap-3 text-[12px]">
                    {fileHref && (
                      <a href={fileHref} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 font-medium text-accent hover:underline" data-testid="sent-document-file">
                        Open the file
                        <ExternalLink className="size-3" strokeWidth={2} aria-hidden />
                      </a>
                    )}
                    {outlookHref && (
                      <a href={outlookHref} target="_blank" rel="noopener noreferrer" className="inline-flex items-center gap-1 font-medium text-accent hover:underline" data-testid="sent-document-outlook">
                        {f.external_label || "Open in Outlook"}
                        <ExternalLink className="size-3" strokeWidth={2} aria-hidden />
                      </a>
                    )}
                  </div>
                </li>
              );
            })}
          </ul>
          {list.more && (
            <button type="button" onClick={more} disabled={busy} className="cursor-pointer text-[12.5px] font-medium text-accent hover:underline disabled:opacity-60" data-testid="sent-documents-more">
              {busy ? "Finding more..." : "Show more"}
            </button>
          )}
        </>
      )}
    </section>
  );
}
