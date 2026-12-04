"use client";

// Projects as a living ledger, read like a roadmap sheet: one row per workstream (Mission
// Control projects, Planner plans, Workbench items) with who has the ball, how far it is, what
// blocks it and when it last moved. A row opens under itself: the steps in progress, the emails
// on it, and handing it to Assist. Every row is reachable ("Show all"); nothing is dropped.
import { Fragment, useEffect, useMemo, useState } from "react";
import { plainError } from "@/lib/errors";
import { safeHref } from "@/lib/format";
import { getProjectDetail, leaseProjectToAgent, type ProjectDetail, type ProjectItem, type ProjectRoadmapResponse, type ProjectStage } from "@/lib/projects-api";
import { useViewingAs } from "@/components/view-as";
import { dayWords, sentence } from "./model";

const SHOWN = 12;
const STAGE_ORDER: Record<ProjectStage, number> = { blocked: 0, waiting: 1, active: 2, scoping: 3, ready_to_ship: 4, done: 5 };
const SOURCE: Record<string, string> = { mc: "Mission Control", planner: "Planner", user: "Workbench" };

/** The ledger's order: the person's own first (ball, then on it), then what moved most recently
 *  (a plan nobody touched for months sinks, whatever its stage); a tie goes to the more blocked.
 *  Done rows are kept for "Show finished". */
export function ledgerOrder(items: ProjectItem[]): { open: ProjectItem[]; done: ProjectItem[] } {
  const own = (p: ProjectItem) => (p.ball_mine ? 0 : p.mine ? 1 : 2);
  const sorted = [...items].sort((a, b) => own(a) - own(b) || (b.last_activity ?? "").localeCompare(a.last_activity ?? "") || STAGE_ORDER[a.stage] - STAGE_ORDER[b.stage]);
  return { open: sorted.filter((p) => p.stage !== "done"), done: sorted.filter((p) => p.stage === "done") };
}

export function progressWords(p: ProjectItem): string {
  const m = p.measure;
  if (!m || !m.total) return p.progress_pct != null ? `${p.progress_pct}%` : "No tasks counted";
  return `${m.done.toLocaleString("en-CA")} of ${m.total.toLocaleString("en-CA")} done (${m.progress_pct ?? p.progress_pct ?? 0}%)`;
}

function Row({ p, open, onToggle }: { p: ProjectItem; open: boolean; onToggle: () => void }) {
  const late = p.stage === "blocked";
  return (
    <tr className={`cursor-pointer align-top transition-colors hover:bg-[var(--w-hover)] ${open ? "bg-[var(--w-hover)]" : ""}`} onClick={onToggle} data-testid="wp-ledger-row">
      <td className="border-t border-[var(--w-line)] px-4 py-3">
        <button type="button" className="text-left text-[14px] font-medium leading-5 text-[var(--w-ink)]" aria-expanded={open} onClick={(e) => { e.stopPropagation(); onToggle(); }}>{p.title}</button>
        <span className="block text-[13px] text-[var(--w-ink-3)]">{SOURCE[p.source] ?? p.source}{p.mine || p.ball_mine ? ", yours" : ""}</span>
      </td>
      <td className="border-t border-[var(--w-line)] px-4 py-3 text-[14px] text-[var(--w-ink)]">
        {p.ball_mine ? "You" : p.ball_in_court || p.owner || <span className="text-[var(--w-ink-3)]">Nobody named</span>}
        {p.agent_lease.status === "running" || p.agent_lease.status === "queued" ? <span className="block text-[13px] text-[var(--w-ink-2)]">Assist is working on it</span> : null}
      </td>
      <td className="whitespace-nowrap border-t border-[var(--w-line)] px-4 py-3 text-[14px] tabular-nums text-[var(--w-ink-2)]">{progressWords(p)}</td>
      <td className={`border-t border-[var(--w-line)] px-4 py-3 text-[14px] ${late ? "text-[var(--w-amber)]" : "text-[var(--w-ink-2)]"}`}>
        {p.blockers.length ? sentence(p.blockers.map((b) => b.label).join("; ")) : "Nothing blocks it"}
      </td>
      <td className="border-t border-[var(--w-line)] px-4 py-3 text-[14px] tabular-nums text-[var(--w-ink-2)]">{p.last_activity ? dayWords(p.last_activity) : "Not recorded"}</td>
    </tr>
  );
}

function Opened({ p, onLeased }: { p: ProjectItem; onLeased: (p: ProjectItem) => void }) {
  const viewing = useViewingAs();
  const [d, setD] = useState<ProjectDetail | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [all, setAll] = useState(false);
  const [asking, setAsking] = useState(false);
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const ctl = new AbortController();
    getProjectDetail(p.id, ctl.signal).then((x) => !ctl.signal.aborted && setD(x), (e) => !ctl.signal.aborted && setErr(plainError(e)));
    return () => ctl.abort();
  }, [p.id]);
  const steps = useMemo(() => {
    const open = d?.open_tasks ?? [];
    // what blocks the project first (an approval waiting, then a step past due), then the steps
    // people marked as being worked on, then the rest
    const rank = (t: (typeof open)[number]) => (t.gates_pending ? 0 : t.overdue ? 1 : t.state === "progress" ? 2 : 3);
    return [...open].sort((a, b) => rank(a) - rank(b) || (a.due ?? "9").localeCompare(b.due ?? "9"));
  }, [d]);
  const shown = all ? steps : steps.slice(0, 5);
  const lease = async () => {
    setBusy(true);
    setErr(null);
    try {
      onLeased(await leaseProjectToAgent(p.id, { confirmed: true }));
      setAsking(false);
    } catch (e) {
      setErr(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="grid gap-6 px-4 py-4 text-[14px] leading-6 md:grid-cols-[2fr_1fr]" data-testid="wp-ledger-open">
      <div className="space-y-2">
        <h3 className="font-medium text-[var(--w-ink)]">What is open, what blocks it first</h3>
        {p.notes && <p className="text-[var(--w-ink-2)]">{sentence(p.notes)}</p>}
        {!d && !err && <p className="text-[var(--w-ink-3)]" aria-busy="true">Reading the open tasks in {SOURCE[p.source] ?? "its system"}</p>}
        {err && <p className="text-[var(--w-red)]" role="alert">{err}</p>}
        {d && steps.length === 0 && <p className="text-[var(--w-ink-2)]">No open task.</p>}
        {shown.length > 0 && (
          <ul className="divide-y divide-[var(--w-line)]">
            {shown.map((t) => {
              const taskHref = safeHref(t.open_url);
              return (
                <li key={t.id} className="flex items-start gap-4 py-1.5">
                  <span className="min-w-0 flex-1 text-[var(--w-ink)]">
                    {taskHref ? <a href={taskHref} target="_blank" rel="noopener noreferrer" className="hover:underline">{t.title}</a> : t.title}
                  </span>
                  <span className="shrink-0 text-right text-[13px] text-[var(--w-ink-2)]">
                    {[t.assignee, t.gates_pending ? "waits on an approval" : t.overdue ? `late${t.due ? ` since ${dayWords(t.due)}` : ""}` : t.state === "progress" ? "in progress" : t.due ? `due ${dayWords(t.due)}` : ""].filter(Boolean).join(", ")}
                  </span>
                </li>
              );
            })}
          </ul>
        )}
        {steps.length > 5 && (
          <button type="button" className="text-[13px] font-medium text-[var(--w-accent)] hover:underline" onClick={() => setAll((a) => !a)}>
            {all ? "Show fewer" : `Show all ${steps.length} open tasks`}
          </button>
        )}
      </div>
      <div className="space-y-4">
        <div className="space-y-1">
          <h3 className="font-medium text-[var(--w-ink)]">Emails on it</h3>
          {p.threads.length ? (
            <ul>{p.threads.map((t) => <li key={t.handle} className="text-[var(--w-ink-2)]">{t.subject || "An email"}, added by {t.added_by}</li>)}</ul>
          ) : (
            <p className="text-[var(--w-ink-2)]">None yet. Add one from the email in Assist with Add to project.</p>
          )}
        </div>
        <div className="space-y-1.5">
          <h3 className="font-medium text-[var(--w-ink)]">Assist on this project</h3>
          {p.agent_lease.status !== "none" ? (
            <p className="text-[var(--w-ink-2)]">{sentence(p.agent_lease.progress || p.agent_lease.summary || `Handed over by ${p.agent_lease.by}, ${p.agent_lease.status}`)}</p>
          ) : asking ? (
            <div className="space-y-2">
              <p className="text-[var(--w-ink-2)]">Assist reads the project, its tasks and its emails, then prepares what to do for your approval. It sends and writes nothing on its own. This runs the model, which costs money.</p>
              <div className="flex gap-2">
                <button type="button" className="btn btn-primary" disabled={busy} onClick={() => void lease()}>Hand it to Assist</button>
                <button type="button" className="btn btn-quiet" onClick={() => setAsking(false)}>Not now</button>
              </div>
            </div>
          ) : (
            <button type="button" className="btn" disabled={Boolean(viewing)} title={viewing ? "Read only while you view as someone else" : undefined} onClick={() => setAsking(true)}>Hand to Assist</button>
          )}
        </div>
        {safeHref(p.open_url) && <a href={safeHref(p.open_url)!} target="_blank" rel="noopener noreferrer" className="inline-block text-[13px] font-medium text-[var(--w-accent)] hover:underline">{p.open_label || "Open it"}</a>}
      </div>
    </div>
  );
}

export function ProjectLedger({ data, error, onRetry }: { data: ProjectRoadmapResponse | null; error: string | null; onRetry: () => void }) {
  const [openId, setOpenId] = useState<string | null>(null);
  const [all, setAll] = useState(false);
  const [finished, setFinished] = useState(false);
  const [leased, setLeased] = useState<Record<string, ProjectItem>>({});
  const items = useMemo(() => (data?.items ?? []).map((p) => leased[p.id] ?? p), [data, leased]);
  const { open, done } = useMemo(() => ledgerOrder(items), [items]);
  const rows = [...(all ? open : open.slice(0, SHOWN)), ...(finished ? done : [])];
  const s = data?.summary;
  return (
    <section aria-labelledby="wp-projects" className="space-y-2" data-testid="wp-projects">
      <div className="flex items-baseline justify-between gap-4">
        <h2 id="wp-projects" className="text-[16px] font-semibold text-[var(--w-ink)]">Projects</h2>
        {s && <p className="text-[13px] text-[var(--w-ink-3)] tabular-nums">{s.active_projects} active, {s.blocked} blocked, {s.tasks_closed_7d.toLocaleString("en-CA")} tasks closed in the last 7 days</p>}
      </div>
      {error ? (
        <p className="text-[14px] text-[var(--w-ink-2)]" role="alert">The projects could not be read: {error} <button type="button" className="font-medium text-[var(--w-accent)] hover:underline" onClick={onRetry}>Try again</button></p>
      ) : !data ? (
        <p className="text-[14px] text-[var(--w-ink-3)]" aria-busy="true">Reading Mission Control and Planner</p>
      ) : (
        <>
          {(data.parts ?? []).filter((x) => x.status !== "ok").map((x) => <p key={x.source} className="text-[13px] text-[var(--w-amber)]">{x.note}</p>)}
          <div className="overflow-hidden rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)]">
            <table className="w-full border-separate border-spacing-0" data-testid="wp-ledger">
              <thead>
                <tr className="text-left text-[13px] text-[var(--w-ink-3)]">
                  <th className="w-[30%] px-4 py-2 font-normal">Workstream</th>
                  <th className="w-[15%] px-4 py-2 font-normal">Who has the ball</th>
                  <th className="w-[17%] px-4 py-2 font-normal">Progress</th>
                  <th className="px-4 py-2 font-normal">Blocker</th>
                  <th className="w-[11%] whitespace-nowrap px-4 py-2 font-normal">Last moved</th>
                </tr>
              </thead>
              <tbody>
                {rows.map((p) => (
                  <Fragment key={p.id}>
                    <Row p={p} open={openId === p.id} onToggle={() => setOpenId((o) => (o === p.id ? null : p.id))} />
                    {openId === p.id && (
                      <tr><td colSpan={5} className="border-t border-[var(--w-line)] bg-[var(--w-canvas)]"><Opened p={p} onLeased={(x) => setLeased((m) => ({ ...m, [x.id]: x }))} /></td></tr>
                    )}
                  </Fragment>
                ))}
              </tbody>
            </table>
          </div>
          <div className="flex gap-5 text-[13px]">
            {open.length > SHOWN && (
              <button type="button" className="font-medium text-[var(--w-accent)] hover:underline" onClick={() => setAll((a) => !a)}>{all ? "Show fewer" : `Show all ${open.length} open projects`}</button>
            )}
            {done.length > 0 && (
              <button type="button" className="font-medium text-[var(--w-accent)] hover:underline" onClick={() => setFinished((f) => !f)}>{finished ? "Hide finished" : `Show ${done.length} finished`}</button>
            )}
          </div>
        </>
      )}
    </section>
  );
}
