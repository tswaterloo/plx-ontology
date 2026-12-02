"use client";

import { eastern } from "@/components/shell";
import type { OpsSpend } from "@/lib/api";

const usd = (n: number) => `$${n >= 100 ? Math.round(n).toLocaleString("en-US") : n.toFixed(2)}`;
const JOBS_SHOWN = 8;

/** The hour (UTC, "2026-12-02T16") as US Eastern ("12:00 PM ET", with the day when it is not today). */
function hourET(hour: string): string {
  return eastern(`${hour}:00:00Z`);
}

/** Where the model money went in the last day: per job, with the dearest hours (owner 12-02: a spike
 * like the autopilot feed's $23 hour must be visible, not found in a bill). */
export function SpendSection({ spend }: { spend?: OpsSpend | null }) {
  if (!spend) return null;
  if (spend.status !== "ok") {
    return (
      <section className="space-y-2 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs" data-testid="ops-spend">
        <h2 className="text-[15px] font-semibold text-fg">Model spend by job</h2>
        <p className="text-[13px] text-late">Not known: {spend.reason ?? "the usage files could not be read"}.</p>
      </section>
    );
  }
  const jobs = spend.jobs.slice(0, JOBS_SHOWN);
  const rest = spend.jobs.slice(JOBS_SHOWN);
  const dear = [...spend.hourly].sort((a, b) => b.usd - a.usd).slice(0, 3);
  return (
    <section className="space-y-3 rounded-[14px] border border-border/70 bg-bg/95 p-5 shadow-xs" data-testid="ops-spend">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-[15px] font-semibold text-fg">Model spend by job, last {spend.hours ?? 24} hours</h2>
        <p className="text-[13px] tabular-nums text-muted">{usd(spend.total_usd ?? 0)} in all, at the API price of each call</p>
      </div>
      {(spend.spikes ?? []).length > 0 && (
        <p className="text-[13px] font-semibold text-late" data-testid="ops-spend-spikes">
          {(spend.spikes ?? []).map((s) => `${s.source} spent ${usd(s.usd)} in the hour of ${hourET(s.hour)} (usually ${usd(s.usual_usd)})`).join("; ")}.
        </p>
      )}
      <table className="w-full text-left text-[13.5px]">
        <thead>
          <tr className="text-[12px] text-muted">
            <th className="py-1.5 pr-4 font-medium">Job</th>
            <th className="px-3 py-1.5 font-medium">Started by</th>
            <th className="px-3 py-1.5 font-medium">Model</th>
            <th className="px-3 py-1.5 text-right font-medium">Calls</th>
            <th className="py-1.5 pl-3 text-right font-medium">Cost</th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border/60">
          {jobs.map((j) => (
            <tr key={`${j.source}|${j.caller}|${j.model}`}>
              <td className="py-1.5 pr-4 font-medium text-fg">{j.source}</td>
              <td className="px-3 py-1.5 text-muted">{j.caller === "-" ? "a person at the keyboard" : j.caller}</td>
              <td className="px-3 py-1.5 text-muted">{j.model.replace(/^claude-/, "")}</td>
              <td className="px-3 py-1.5 text-right tabular-nums text-muted">{j.requests.toLocaleString("en-US")}</td>
              <td className="py-1.5 pl-3 text-right tabular-nums text-fg">{usd(j.usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
      {rest.length > 0 && (
        <p className="text-[12.5px] text-muted">{rest.length} more rows, {usd(rest.reduce((n, j) => n + j.usd, 0))} together.</p>
      )}
      {dear.length > 0 && (
        <p className="text-[12.5px] text-muted" data-testid="ops-spend-hours">
          Dearest hours: {dear.map((h) => `${hourET(h.hour)} ${usd(h.usd)} (${Object.entries(h.by_source).slice(0, 2).map(([s, c]) => `${s} ${usd(c)}`).join(", ")})`).join("; ")}.
        </p>
      )}
      {(spend.unreadable_lines ?? 0) > 0 && (
        <p className="text-[12.5px] text-late">{spend.unreadable_lines} usage lines could not be read and are not counted.</p>
      )}
    </section>
  );
}
