"use client";

import Link from "next/link";
import type { SourceView } from "@/lib/types";

type Summary = NonNullable<SourceView["summary"]>;

/**
 * A business record as its governed view holds it (`record_summary` on the API): what it is,
 * its number, its party (linked), its key facts, its related records (each opens its own
 * page) and every one of its lines. Leads the record popup and the record page, ahead of the
 * raw fields a source happens to carry.
 */
export function RecordSummaryBlock({
  summary,
  note,
  onOpen,
}: {
  summary?: Summary | null;
  note?: string | null;
  /** Opens a linked record in place (the popup's own stack); a plain link without it. */
  onOpen?: (handle: string) => void;
}) {
  if (!summary) {
    return note ? (
      <p className="text-[12.5px] leading-5 text-muted" data-testid="record-summary-note">
        {note}
      </p>
    ) : null;
  }
  const open = (label: string, handle?: string | null, href?: string | null) => {
    if (!href) return <span>{label}</span>;
    if (onOpen && handle) {
      return (
        <button
          type="button"
          onClick={() => onOpen(handle)}
          className="text-left text-accent hover:underline cursor-pointer"
        >
          {label}
        </button>
      );
    }
    return (
      <Link href={href} className="text-accent hover:underline">
        {label}
      </Link>
    );
  };
  const rows: { label: string; value: React.ReactNode }[] = [];
  if (summary.party) {
    const partyHandle = summary.party_url ? new URL(summary.party_url, "http://x").searchParams.get("handle") : null;
    rows.push({ label: summary.party_label ?? "Party", value: open(summary.party, partyHandle, summary.party_url) });
  }
  for (const f of summary.facts ?? []) rows.push({ label: f.label, value: f.value });
  for (const r of summary.related ?? []) rows.push({ label: r.label, value: open(r.value, r.handle, r.open_url) });
  const lines = summary.lines ?? [];
  const cols = summary.line_columns ?? [];
  return (
    <section className="space-y-3" data-testid="record-summary">
      <p className="text-[12px] leading-4 text-muted">
        {summary.kind}
        {summary.number ? <span className="text-fg"> {summary.number}</span> : null}
      </p>
      {rows.length > 0 && (
        <dl className="grid grid-cols-[minmax(110px,max-content)_1fr] gap-x-4 gap-y-1.5 text-[13px] leading-5">
          {rows.map((r, i) => (
            <div key={`${r.label}-${i}`} className="contents">
              <dt className="text-muted">{r.label}</dt>
              <dd className="min-w-0 break-words text-fg">{r.value}</dd>
            </div>
          ))}
        </dl>
      )}
      {lines.length > 0 && (
        <div className="space-y-1.5" data-testid="record-summary-lines">
          <h3 className="text-[12px] leading-4 font-medium text-muted">
            Lines <span className="num text-faint">{lines.length}</span>
          </h3>
          <div className="overflow-x-auto">
            <table className="w-full text-[12.5px] leading-5">
              <thead>
                <tr className="text-left text-muted">
                  {cols.map((c) => (
                    <th key={c} className="pr-3 pb-1 font-normal whitespace-nowrap">
                      {c}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {lines.map((l, i) => (
                  <tr key={l.handle ?? i} className="border-t border-border/60 align-top">
                    {cols.map((c, j) => (
                      <td key={c} className="py-1 pr-3 tabular-nums">
                        {j === 0 && l.handle ? open(l.cells?.[j] ?? "line", l.handle, `/source?handle=${encodeURIComponent(l.handle)}`) : l.cells?.[j] ?? ""}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </section>
  );
}
