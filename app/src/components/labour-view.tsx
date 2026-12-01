import { useState } from "react";
import { getLabour } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { formatDate, groupDigits } from "@/lib/format";
import type { LabourPage } from "@/lib/types";

const weekLabel = (iso: string) => (iso ? formatDate(iso, { short: true }) || iso : "-");
const fmtNum = (v: string | number | null | undefined) => (v == null ? "" : groupDigits(String(v)));

/** Department and week labour hours: totals only (hours, overtime, headcount-days), the
 * overtime trend and spikes. Never a person; the server sends nothing per person. */
export function LabourView({ page: first }: { page: LabourPage }) {
  // the last 12 weeks come first (the page was 355 KB with every week since 2023)
  const [every, setEvery] = useState<LabourPage | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);
  const page = every ?? first;
  const earlier = async () => {
    setBusy(true);
    setProblem(null);
    try {
      setEvery(await getLabour(undefined, true));
    } catch (e) {
      setProblem(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  if (page.state !== "ready") {
    return (
      <p role="note" className="text-[13px] text-muted" data-testid="labour-note">
        {page.note}
      </p>
    );
  }
  const latest = new Map<string, LabourPage["weeks"][number]>();
  for (const w of page.weeks) if (!w.run) latest.set(w.department, w);
  const runs = page.weeks.filter((w) => w.run);
  return (
    <div className="space-y-4">
      {page.alerts.length > 0 && (
        <ul aria-label="Overtime spikes" className="space-y-1.5">
          {page.alerts.map((a) => (
            <li key={a.department + a.week} className="rounded-lg border border-border/70 border-l-2 border-l-risk bg-risk-soft px-3.5 py-2.5 text-[13px] text-fg">
              Overtime spike in <span className="font-medium capitalize">{a.department}</span>: <span className="num font-medium">{fmtNum(a.overtime_hours)} h</span> in the week of {weekLabel(a.week)}, <span className="num font-semibold text-late">{fmtNum(a.rise_percent)}% over</span> its{" "}
              {a.baseline_weeks}-week median of <span className="num">{fmtNum(a.baseline_median)} h</span>.
            </li>
          ))}
        </ul>
      )}
      <div className="overflow-x-auto rounded-lg border border-border/70">
        <table className="w-full border-collapse text-[13px]" aria-label="Latest week by department">
          <thead>
            <tr className="border-b border-border bg-bg-subtle/60 text-left text-[12px] text-muted">
              <th scope="col" className="px-3.5 py-2 font-medium">Department</th>
              <th scope="col" className="px-3 py-2 font-medium">Week of</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">Hours</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">Overtime</th>
              <th scope="col" className="px-3 py-2 text-right font-medium">Headcount-days</th>
              <th scope="col" className="px-3.5 py-2 text-right font-medium">Sheets</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-border/60">
            {[...latest.values()].map((w) => (
              <tr key={w.department} className="transition-colors duration-150 hover:bg-row-on/60">
                <td className="px-3.5 py-2.5 font-medium capitalize text-fg">{w.department}</td>
                <td className="num px-3 py-2.5 whitespace-nowrap text-muted">{weekLabel(w.week)}</td>
                <td className="num px-3 py-2.5 text-right font-medium text-fg">{fmtNum(w.hours)}</td>
                <td className="num px-3 py-2.5 text-right text-muted">
                  {w.overtime_hours != null ? fmtNum(w.overtime_hours) : (w.overtime_basis === "fewer_than_3" ? "Fewer than 3 people" : "Not on the sheets")}
                </td>
                <td className="num px-3 py-2.5 text-right text-muted">{w.headcount_days != null ? fmtNum(w.headcount_days) : "Not on the sheets"}</td>
                <td className="num px-3.5 py-2.5 text-right text-muted">{fmtNum(w.sources.length)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {page.trend.map((t) => (
        <section key={t.department} aria-label={`${t.department} trend`} className="space-y-1.5">
          <h3 className="text-[12.5px] font-medium text-muted">
            <span className="capitalize text-fg">{t.department}</span>: weekly hours (overtime)
          </h3>
          <ol className="flex flex-wrap gap-1.5 text-[12px] text-muted">
            {t.points.slice(-12).map((p) => (
              <li key={p.week} className="num rounded-md border border-border/60 bg-bg-subtle/50 px-2.5 py-1">
                <span className="text-faint">{weekLabel(p.week)}</span>{" "}
                <span className="font-medium text-fg">{fmtNum(p.hours)}</span>{" "}
                <span className="text-muted">({p.overtime_hours != null ? fmtNum(p.overtime_hours) : "-"})</span>
              </li>
            ))}
          </ol>
        </section>
      ))}
      {runs.length > 0 && (
        <div className="overflow-x-auto rounded-lg border border-border/70">
          <table className="w-full border-collapse text-[13px]" aria-label="Hours by run or order">
            <thead>
              <tr className="border-b border-border bg-bg-subtle/60 text-left text-[12px] text-muted">
                <th scope="col" className="px-3.5 py-2 font-medium">Department</th>
                <th scope="col" className="px-3 py-2 font-medium">Week of</th>
                <th scope="col" className="px-3 py-2 font-medium">Run or order</th>
                <th scope="col" className="px-3.5 py-2 text-right font-medium">Hours</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-border/60">
              {runs.map((w) => (
                <tr key={w.department + w.week + w.run} className="transition-colors duration-150 hover:bg-row-on/60">
                  <td className="px-3.5 py-2 capitalize text-fg">{w.department}</td>
                  <td className="num px-3 py-2 whitespace-nowrap text-muted">{weekLabel(w.week)}</td>
                  <td className="px-3 py-2 text-fg">{w.run}</td>
                  <td className="num px-3.5 py-2 text-right font-medium text-fg">{fmtNum(w.hours)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {page.older && (
        <p className="text-[12.5px] text-muted">
          The last 12 weeks are shown.{" "}
          <button type="button" className="font-medium text-fg underline underline-offset-2 cursor-pointer disabled:cursor-default disabled:opacity-50" disabled={busy} onClick={earlier}>
            {busy ? "Loading..." : "Show every week"}
          </button>
          {problem && <span role="alert" className="ml-2 text-late">{problem}</span>}
        </p>
      )}
      <p className="text-[12px] text-faint">{page.note} Hours only; pay is never read.</p>
    </div>
  );
}
