"use client";

import { ArrowUpRight } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useState } from "react";
import { getSourceRecords } from "@/lib/api";
import { ApiError } from "@/lib/errors";
import { listNames, plural, recordLabel, safeHref, typeLabel } from "@/lib/format";
import { fixBrokenSingular } from "@/lib/record";
import type { SourceRecords } from "@/lib/types";

type Row = NonNullable<SourceRecords["records"]>[number];

const BARE_DOMAIN_RE = /^(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,}$/i;

function rowKindLabel(row: Row, name: string): string {
  const rawKind = fixBrokenSingular(typeLabel(row.record.type));
  if (rawKind === "Person" && BARE_DOMAIN_RE.test(name.trim())) return "Email domain";
  return rawKind;
}

function cleanRowLink(kind: string, link: string | null | undefined): string | null {
  if (!link) return null;
  let text = fixBrokenSingular(link.trim());
  if (!text) return null;
  // Strip duplicated leading kind prefix ("Attachment attached to" beside kind "Attachment")
  const escaped = kind.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  text = text.replace(new RegExp(`^${escaped}\\s+`, "i"), "").trim();
  if (!text || text.toLowerCase() === kind.toLowerCase()) return null;
  if (/^attached to$/i.test(text)) return "Attached to this email";
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The records citing a source, read as the reader may (null while reading; "failed" when it couldn't be read). */
export function useSourceRecords(handle: string): SourceRecords | null | "failed" {
  const [got, setGot] = useState<SourceRecords | null | "failed">(null);
  useEffect(() => {
    if (!handle.trim()) {
      setGot(null);
      return;
    }
    const c = new AbortController();
    setGot(null);
    getSourceRecords(handle, c.signal)
      .then(setGot)
      // a source opened through the reader's own host (an attached original) has no record
      // list here: not found reads as nothing to show, never as a failure
      .catch((e) => !c.signal.aborted && setGot(e instanceof ApiError && e.status === 404 ? { handle, records: [], served: false, truncated: false } : "failed"));
    return () => c.abort();
  }, [handle]);
  return got;
}

/** The one line under a source's title: the record it was read into, then what links to that
 *  ("Read into PO 90412; linked to Maple Leaf Soapworks and SO 77120"), each named when there
 *  are at most three, else counted ("linked to 14 records"); the panel lists every one. */
export function citedLine(got: SourceRecords): string | null {
  const rows = got.records ?? [];
  if (!got.served || rows.length === 0) return null;
  const named = (r: Row) => recordLabel(r.record.type, r.record.label);
  const from = rows.filter((r) => r.how === "from");
  const linked = rows.filter((r) => r.how !== "from");
  const atLeast = got.truncated ? "at least " : "";
  const part = (verb: string, list: Row[]) =>
    list.length === 0 ? null : list.length > 3 ? `${verb} ${atLeast}${plural(list.length, "record")}` : `${verb} ${listNames(list.map(named))}`;
  const lead = part(from.length ? "Read into" : "Linked to", from.length ? from : linked);
  const tail = from.length ? part("linked to", linked) : null;
  return tail ? `${lead}; ${tail}` : lead;
}

function RecordRow({ row }: { row: Row }) {
  const href = safeHref(row.record.open_url);
  const name = recordLabel(row.record.type, row.record.label);
  const kind = rowKindLabel(row, name);
  const linkText = cleanRowLink(kind, row.link);
  const inner = (
    <div className="flex w-full items-start justify-between gap-2">
      <div className="min-w-0 flex-1">
        <span className="block break-words text-[13px] leading-5 font-medium text-fg">{name}</span>
        <span className="mt-0.5 flex flex-wrap items-center gap-x-1.5 text-[11.5px] leading-4 text-muted">
          <span>{kind}</span>
          {linkText && (
            <>
              <span aria-hidden className="text-faint">·</span>
              <span className="break-words text-faint">{linkText}</span>
            </>
          )}
        </span>
      </div>
      {href && <ArrowUpRight className="mt-1 size-3.5 shrink-0 text-faint" aria-hidden />}
    </div>
  );
  return (
    <li>
      {href ? (
        <Link
          href={href}
          className="block rounded-xl border border-border/60 bg-bg/70 px-3 py-2 transition-colors hover:border-border-strong hover:bg-hover"
        >
          {inner}
        </Link>
      ) : (
        <span className="block rounded-xl border border-border/60 bg-bg/50 px-3 py-2">{inner}</span>
      )}
    </li>
  );
}

/** The source page's "On records" part: the records this source was read into, then the records linked to them. */
export function SourceRecordsPanel({ got }: { got: SourceRecords | null | "failed" }) {
  if (got === null)
    return (
      <section data-testid="source-records" aria-busy="true">
        <h2 className="mb-2 text-[12px] leading-4 font-medium text-muted">On records</h2>
        <p className="text-[12px] leading-4 text-faint">Reading which records cite it</p>
      </section>
    );
  if (got === "failed")
    return (
      <section data-testid="source-records">
        <h2 className="mb-2 text-[12px] leading-4 font-medium text-muted">On records</h2>
        <p className="text-[12px] leading-4 text-muted">The records citing it couldn&apos;t be read just now.</p>
      </section>
    );
  if (!got.served) return null;
  const records = got.records ?? [];
  const from = records.filter((r) => r.how === "from");
  const linked = records.filter((r) => r.how !== "from");
  return (
    <section data-testid="source-records">
      <h2 className="mb-2 text-[12px] leading-4 font-medium text-muted">
        On records <span className="num font-normal text-faint">{records.length}</span>
      </h2>
      {records.length === 0 && <p className="text-[12px] leading-4 text-muted">No record you can open cites it.</p>}
      {from.length > 0 && (
        <>
          <h3 className="mt-1 mb-1.5 text-[11px] leading-4 tracking-[0.02em] text-faint">Read into</h3>
          <ul className="space-y-1.5" data-testid="source-records-from">
            {from.map((r) => (
              <RecordRow key={r.record.object_id} row={r} />
            ))}
          </ul>
        </>
      )}
      {linked.length > 0 && (
        <>
          <h3 className="mt-3 mb-1.5 text-[11px] leading-4 tracking-[0.02em] text-faint">Linked to {from.length > 0 ? "those" : "it"}</h3>
          <ul className="space-y-1.5" data-testid="source-records-linked">
            {linked.map((r) => (
              <RecordRow key={r.record.object_id} row={r} />
            ))}
          </ul>
        </>
      )}
      {got.truncated && <p className="mt-2 text-[12px] leading-4 text-muted">More records cite it; the first 40 are listed.</p>}
    </section>
  );
}
