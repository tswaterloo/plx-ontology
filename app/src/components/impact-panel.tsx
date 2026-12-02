"use client";

// A customer order's Why panel: its links followed back to what held it up (late supply, no
// supplier reply, a short receipt, a QC hold, a cost jump, freight). Read on demand, as the
// reader reads it; nothing is written. The what-if panel (a typed delay or price change walked
// downstream) was taken off record pages on 12-02: no one used it and it read no real change.

import Link from "next/link";
import { useCallback, useEffect, useRef, useState } from "react";
import { getImpactWhy, peekFresh, prefetchImpactWhy, prefetchRecordHref, impactWhyPath } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { readable, safeHref } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import type { ImpactPanel as Panel } from "@/lib/types";
import { SectionTitle } from "./record/parts";

const ORDERS = new Set(["SalesOrder"]);

export function impactApplies(type: string): boolean {
  return ORDERS.has(type);
}

const CAUSE_WORDS: Record<NonNullable<Panel["causes"]>[number]["cause"], string> = {
  late_supply: "Late supply",
  supplier_no_reply: "No supplier reply",
  short_receipt: "Short receipt",
  qc_hold: "QC hold",
  cost_jump: "Cost jump",
  freight: "Freight",
};

function Tier({ tier }: { tier: "firm" | "lead" }) {
  return tier === "lead" ? <span className="ml-1.5 rounded bg-risk-soft px-1 text-[11px] text-risk">possible</span> : null;
}

export function ImpactCard({ type, id }: { type: string; id: string }) {
  const [panel, setPanel] = useState<Panel | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const abort = useRef<AbortController | null>(null);

  const run = useCallback(() => {
    const cached = peekFresh?.<Panel>(impactWhyPath(type, id));
    if (cached) {
      setPanel(cached);
      setError(null);
      return;
    }
    abort.current?.abort();
    const ctl = new AbortController();
    abort.current = ctl;
    setBusy(true);
    setError(null);
    getImpactWhy(type, id, ctl.signal)
      .then((p) => setPanel(p))
      .catch((e) => {
        if (!ctl.signal.aborted) setError(plainError(e));
      })
      .finally(() => {
        if (!ctl.signal.aborted) setBusy(false);
      });
  }, [type, id]);

  useEffect(() => () => abort.current?.abort(), []);

  if (!impactApplies(type)) return null;
  return (
    <section data-testid="impact">
      <SectionTitle>Why</SectionTitle>
      <p className="-mt-1 mb-2 text-[12px] leading-4 text-muted">Follows this order&apos;s links back to what held it up.</p>
      <button
        type="button"
        className="h-8 cursor-pointer rounded-lg border border-border px-3 text-[13px] hover:bg-hover disabled:cursor-default disabled:opacity-50"
        onClick={run}
        {...hoverPrefetchProps(`impact:why:${type}:${id}`, () => prefetchImpactWhy?.(type, id))}
        disabled={busy}
        aria-busy={busy || undefined}
      >
        {busy ? "Following links" : "Find causes"}
      </button>
      {error && <p role="alert" className="mt-2 text-[13px] text-late">{error}</p>}
      {panel && <ImpactBody panel={panel} />}
    </section>
  );
}

function RecordLink({ r }: { r: { open_url: string; label: string } }) {
  const href = safeHref(r.open_url);
  return href ? (
    <Link href={href} {...hoverPrefetchProps(`imp-rec:${href}`, () => prefetchRecordHref?.(href))} className="hover:underline">
      {r.label}
    </Link>
  ) : (
    <span>{r.label}</span>
  );
}

export function ImpactBody({ panel: raw }: { panel: Panel }) {
  const panel = { ...raw, causes: raw.causes ?? [], unknown: raw.unknown ?? [] };
  if (!panel.applies) return <p className="mt-2 text-[13px] text-muted">No links to follow from this record.</p>;
  return (
    <div className="mt-3 space-y-3 text-[13px]" data-testid="impact-body">
      <ul className="space-y-1.5">
        {panel.causes.length === 0 && <li className="text-muted">No cause found in the linked records.</li>}
        {panel.causes.map((c, i) => (
          <li key={i}>
            <span className="font-medium">{CAUSE_WORDS[c.cause]}</span>
            <Tier tier={c.tier} />
            <span className="text-muted"> · </span>
            <RecordLink r={c.record} />
            <div className="text-muted">{readable(c.detail)}</div>
          </li>
        ))}
      </ul>
      {(panel.unknown.length > 0 || panel.partial) && (
        <div className="text-[12px] text-muted">
          {panel.partial && (
            <p data-testid="impact-partial">
              {panel.partial_reason === "withheld_by_permission"
                ? "Partial: some linked records are not visible to you, so this shows only what you may read."
                : "Partial: the walk stopped at a bound, so this is a lower bound."}
            </p>
          )}
          <ul className="list-disc pl-4">
            {panel.unknown.map((u, i) => (
              <li key={i}>Unknown: {readable(u)}</li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
