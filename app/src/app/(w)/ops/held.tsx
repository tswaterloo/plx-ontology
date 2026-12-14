"use client";

import { eastern, humanizeIsoTimestamps } from "@/lib/format";
import { opsLine } from "@/components/ops-helpers";
import type { OpsIncident } from "@/lib/api";

/** Items waiting on a named person for one exact ask (deploy/ops/known-alarms.json `waiting_on` + `ask`,
 * operating/ops_known.py): listed with the person, the ask and the dates, never counted as broken. */
export function WaitingSection({ items }: { items?: OpsIncident[] }) {
  if (!items?.length) return null;
  return (
    <div className="min-w-0 space-y-2 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs" data-testid="ops-waiting">
      <div className="border-b border-border pb-2">
        <h3 className="text-[14px] font-semibold text-fg">Waiting on someone ({items.length})</h3>
      </div>
      <ul className="min-w-0 divide-y divide-border/70">
        {items.map((i) => (
          <li key={i.key} className="min-w-0 py-3.5" data-testid={`ops-waiting-${i.key}`}>
            <p className="min-w-0 break-words text-[14px] font-medium text-fg">
              Waiting on {i.known?.waiting_on}: {i.known?.ask}
            </p>
            <p className="mt-1 min-w-0 break-words text-[12.5px] leading-5 text-muted">
              {humanizeIsoTimestamps(opsLine(i.key, i.line))}
            </p>
            <p className="mt-1 min-w-0 break-words text-[12.5px] leading-5 text-muted">
              Since {eastern(i.opened_at)}. Back with the open issues after {eastern(i.known?.until)} if it is still not done.
            </p>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Scores measured against a target (operating/ops_triage.py QUALITY_CHECKS): shown with their reading,
 * improved by product work, not counted as broken jobs. */
export function QualitySection({ items }: { items?: OpsIncident[] }) {
  if (!items?.length) return null;
  return (
    <div className="min-w-0 space-y-2 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs" data-testid="ops-quality">
      <div className="border-b border-border pb-2">
        <h3 className="text-[14px] font-semibold text-fg">Quality below target ({items.length})</h3>
      </div>
      <ul className="min-w-0 divide-y divide-border/70">
        {items.map((i) => (
          <li key={i.key} className="min-w-0 py-3.5" data-testid={`ops-quality-${i.key}`}>
            {i.measures && <p className="min-w-0 break-words text-[14px] font-medium text-fg">{i.measures[0].toUpperCase() + i.measures.slice(1)}</p>}
            <p className="mt-1 min-w-0 break-words text-[12.5px] leading-5 text-muted">{humanizeIsoTimestamps(opsLine(i.key, i.line))}</p>
          </li>
        ))}
      </ul>
    </div>
  );
}
