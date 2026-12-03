"use client";

// The live cards an answer's Cards view shows for what its session read about purchase orders
// and production (`AnswerPayload.state_cards`): a PO's lifecycle (each step recorded, found in
// its mail with the words and the original, or missing, and the update its mail supports with
// Prepare), and the production sections (runs and readiness, QC holds, orders at risk,
// inbound). Each is read again as the person opening it, from the same routes the record
// pages read; nothing is drawn from the answer's own text.

import Link from "next/link";
import { useEffect, useState } from "react";
import { readPath } from "@/lib/api";
import { plainError } from "@/lib/errors";
import type { Answer } from "@/lib/types";
import { PoLifecycleCard, usePoLifecycle } from "./po/po-lifecycle";
import { InboundPanel, OrdersPanel, QcHoldsPanel, RunsPanel } from "./schedule/production-panels";
import type { ScheduleOverviewResponse } from "./schedule/types";
import { LoadProblem } from "./ui/notice";

export type StateCard = NonNullable<Answer["state_cards"]>[number];

function PoCard({ card }: { card: StateCard }) {
  const po = card.ref as string;
  const own = card.handle ? (item: { po_handle: string }) => item.po_handle === card.handle : undefined;
  const state = usePoLifecycle(po, own, {
    handle: card.handle,
    supplier: card.supplier,
    system: card.system,
  });
  if (state.data && state.data.items.length === 0) return null;
  return (
    <article className="rounded-md border border-border bg-surface/50 p-3" data-testid="answer-po-card">
      <div className="mb-2 flex items-baseline justify-between gap-2">
        <span className="font-medium text-fg">
          PO {po}
          {card.supplier ? <span className="ml-2 text-[12px] font-normal text-muted">{card.supplier}</span> : null}
        </span>
        <Link href={`/po/${encodeURIComponent(po)}`} className="text-[12px] text-muted hover:text-fg hover:underline">
          Open the order
        </Link>
      </div>
      <PoLifecycleCard state={state} />
    </article>
  );
}

function useOverview(wanted: boolean): { data: ScheduleOverviewResponse | null; error: string | null; retry: () => void } {
  const [data, setData] = useState<ScheduleOverviewResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [n, setN] = useState(0);
  useEffect(() => {
    if (!wanted) return;
    const ctl = new AbortController();
    setError(null);
    readPath<ScheduleOverviewResponse>("/api/schedule/overview", ctl.signal)
      .then((d) => !ctl.signal.aborted && setData(d))
      .catch((e) => !ctl.signal.aborted && setError(plainError(e)));
    return () => ctl.abort();
  }, [wanted, n]);
  return { data, error, retry: () => setN((x) => x + 1) };
}

function ProductionCards({ sections }: { sections: string[] }) {
  const { data, error, retry } = useOverview(sections.length > 0);
  if (error) return <LoadProblem message={error} onRetry={retry} />;
  if (!data) return <p className="text-[12px] text-muted">Reading production now</p>;
  const ignore = () => undefined;
  return (
    <div className="space-y-3" data-testid="answer-production-cards">
      {sections.includes("runs") && <RunsPanel runs={data.runs ?? []} summary={data.run_summary} onAsk={ignore} />}
      {sections.includes("qc_holds") && (
        <QcHoldsPanel holds={data.qc_holds ?? []} olderCount={data.throughput.production.older_holds} />
      )}
      {sections.includes("orders_at_risk") && (
        <OrdersPanel orders={data.orders ?? []} total={data.orders_total ?? (data.orders ?? []).length} backlog={data.open_backlog} onAsk={ignore} />
      )}
      {sections.includes("inbound") && <InboundPanel inbound={data.inbound} />}
    </div>
  );
}

/** The answer's live PO and production cards; nothing when it read none. */
export function AnswerStateCards({ cards }: { cards: StateCard[] | null | undefined }) {
  const list = cards ?? [];
  const pos = list.filter((c) => c.kind === "po_lifecycle" && c.ref);
  const sections = list.filter((c) => c.kind === "production" && c.section).map((c) => c.section as string);
  if (!pos.length && !sections.length) return null;
  return (
    <div className="space-y-3" data-testid="answer-state-cards">
      {pos.map((card) => (
        <PoCard key={card.handle ?? card.ref ?? ""} card={card} />
      ))}
      {sections.length > 0 && <ProductionCards sections={sections} />}
    </div>
  );
}
