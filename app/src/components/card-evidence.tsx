"use client";

// Why and evidence for one Assist card: the sources it stands on (each opened as you on the
// server), most depended on first, with the line that bears on it and a link into the original
// system, or the reason there is none. Counts say what is not listed; nothing is hidden silently.
import { useEffect, useState } from "react";
import { getCardEvidence, getPieceEvidence, type CardEvidence } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { ExternalLink } from "@/lib/icons";
import { safeHref } from "@/lib/format";
import { EvidenceList } from "./evidence-list";

/** ``top``: show only the most relied-on sources (the rest are in Why & Sources, said).
 *  ``open``: only the way into the original (a button into Outlook, Teams, ...), for a view that
 *  already shows who asked what. */
export function CardEvidencePanel({ itemId, piece, top, open }: { itemId: string; piece?: { jobId: string; n: number }; top?: number; open?: boolean }) {
  // one component for a card and for a piece of a job: the same read, the same list
  const key = piece ? `${piece.jobId}:${piece.n}` : itemId;
  const [got, setGot] = useState<CardEvidence | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const ctl = new AbortController();
    setGot(null);
    setError(null);
    const read = piece ? getPieceEvidence(piece.jobId, piece.n, ctl.signal) : getCardEvidence(itemId, ctl.signal);
    read.then(setGot, (e) => {
      if (!ctl.signal.aborted) setError(plainError(e));
    });
    return () => ctl.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);

  if (error) {
    // the compact view on the draft leaves the failure to Why & Sources, which says it
    if (top !== undefined || open) return null;
    return (
      <p className="text-[13px] text-[var(--w-ink-2)]" role="status" data-testid="card-evidence-error">
        The sources behind this card could not be read just now: {error}
      </p>
    );
  }
  if (!got) {
    if (open) return null;
    return (
      <p className="text-[13px] text-[var(--w-ink-3)]" aria-busy="true" data-testid="card-evidence-loading">
        Opening the sources this card stands on...
      </p>
    );
  }
  const evidence = got.evidence ?? [];
  const notOpened = got.not_opened ?? 0;
  const cited = got.cited ?? 0;
  // what could not be opened for the reader is said; how sources were ranked or de-duplicated is not
  const notes: string[] = [];
  if (notOpened > 0) {
    notes.push(`${notOpened} cited ${notOpened === 1 ? "source" : "sources"} could not be opened for you.`);
  }
  if (open) {
    const first = evidence.filter((e) => safeHref(e.external_url)).slice(0, 2);
    const none = evidence.length > 0 && first.length === 0 ? evidence[0].no_link : null;
    if (first.length === 0 && !none) return null;
    return (
      <div className="flex flex-wrap items-center gap-2" data-testid="card-evidence-open">
        {first.map((e) => (
          <a key={e.handle} href={safeHref(e.external_url)!} target="_blank" rel="noopener noreferrer"
            className="btn btn-sm inline-flex items-center gap-1" data-testid="evidence-open-external">
            <span>{e.external_label || "Open original"}</span>
            <ExternalLink className="size-3.5" aria-hidden />
          </a>
        ))}
        {none && <p className="text-[12px] text-[var(--w-ink-3)]">{none}</p>}
      </div>
    );
  }
  if (top !== undefined) {
    if (evidence.length === 0) return null;
    const more = evidence.length - Math.min(top, evidence.length);
    return (
      <div className="space-y-1.5" data-testid="card-evidence-top">
        <EvidenceList items={evidence.slice(0, top)} />
        {more > 0 && (
          <p className="text-[12px] text-[var(--w-ink-3)]">{more} more in Why &amp; Sources.</p>
        )}
      </div>
    );
  }
  return (
    <div className="space-y-2" data-testid="card-evidence">
      {evidence.length > 0 ? (
        <EvidenceList items={evidence} />
      ) : (
        <p className="text-[13px] text-[var(--w-ink-2)]" data-testid="card-evidence-empty">
          {cited === 0
            ? "This card cites no message or record."
            : "None of the sources this card cites bears on what it says."}
        </p>
      )}
      {notes.length > 0 && (
        <p className="text-[12px] text-[var(--w-ink-3)]" data-testid="card-evidence-counts">{notes.join(" ")}</p>
      )}
    </div>
  );
}
