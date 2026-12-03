"use client";

// Assist's Workflows: say what should happen in words; Assist turns it into a trigger, the work to
// do, and how much it may do alone (Off, Confirm, Auto); it shows what the trigger would have
// caught before you switch it on. Your workflows, what Assist learned you repeat, and starting
// points sit on one page. Every call is the existing /api/assist/workflows route.

import { useState } from "react";
import {
  createAssistWorkflow,
  dryRunAssistWorkflow,
  getAssistWorkflows,
  parseAssistWorkflow,
  pauseAssistWorkflow,
  resumeAssistWorkflow,
  runAssistWorkflow,
  updateAssistWorkflow,
  type AssistWorkflow,
  type AssistWorkflowAutonomyMode,
  type AssistWorkflowDryRunResult,
  type AssistWorkflowParsed,
  type AssistWorkflows,
  type AssistWorkflowTemplate,
} from "@/lib/api";
import { plainError } from "@/lib/errors";
import { useLoad } from "@/app/(main)/live";
import { useViewingAs } from "@/components/view-as";
import { ago } from "./work";

const MODES: { value: AssistWorkflowAutonomyMode; label: string; says: string }[] = [
  { value: "confirm", label: "Confirm", says: "Assist prepares everything; nothing goes out until you confirm." },
  { value: "auto", label: "Auto", says: "Assist sends and writes by itself, inside the limits you set; never money." },
  { value: "off", label: "Off", says: "Kept, but it doesn't run." },
];

export function WorkflowsDesk({ onJob }: { onJob: (jobId: string) => void }) {
  const readOnly = Boolean(useViewingAs());
  const data = useLoad<AssistWorkflows>((s) => getAssistWorkflows(s), []);
  const [draft, setDraft] = useState<AssistWorkflowParsed | null>(null);

  const list = data.data?.workflows ?? [];
  const learned = data.data?.routines ?? [];
  const starts = data.data?.templates ?? [];
  const firing = (data.data as { triggers?: string } | null)?.triggers;

  return (
    <div className="grid gap-8 lg:grid-cols-[minmax(0,1fr)_340px]" data-testid="desk-workflows">
      <div className="min-w-0 space-y-8">
        {!readOnly && <Describe onParsed={setDraft} />}
        {draft && <Shape key={JSON.stringify(draft)} draft={draft} onSaved={() => { setDraft(null); data.retry(); }} onCancel={() => setDraft(null)} />}
        {firing === "off" && (
          <p className="rounded-[10px] border border-[var(--w-line)] bg-[var(--desk)] px-4 py-3 text-[14px] leading-6 text-[var(--w-ink-2)]">
            Scheduled and event workflows don&apos;t start by themselves on this server yet; you can run any of them now by hand.
          </p>
        )}
        <section className="space-y-3">
          <h2 className="text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--w-ink-3)]">Your workflows{list.length ? <span className="pl-1.5 font-normal">{list.length}</span> : null}</h2>
          {data.loading && !data.data ? <p className="text-[14px] text-[var(--w-ink-3)]">Reading your workflows</p>
            : data.error ? <p className="text-[14px] text-[var(--w-ink-2)]">{plainError(data.error)}</p>
            : list.length === 0 ? <p className="text-[15px] leading-7 text-[var(--w-ink-2)]">None yet. Describe one above, or start from one on the right.</p>
            : <ul className="divide-y divide-[var(--w-line)] rounded-[12px] border border-[var(--w-line)] bg-white">{list.map((w) => <Flow key={w.workflow_id} w={w} readOnly={readOnly} onChanged={data.retry} onJob={onJob} />)}</ul>}
        </section>
      </div>
      <aside className="space-y-7">
        {learned.length > 0 && (
          <section className="space-y-2">
            <h2 className="text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--w-ink-3)]">You keep doing this</h2>
            <ul className="space-y-2">
              {learned.slice(0, 5).map((r) => (
                <li key={r.routine_id} className="rounded-[10px] border border-[var(--w-line)] bg-white p-3">
                  <p className="text-[14px] leading-6 text-[var(--w-ink)]">{r.description}</p>
                  {!readOnly && r.suggested_trigger_kind && (
                    <button type="button" className="pt-1 text-[13px] font-medium text-[var(--w-accent)] hover:underline"
                      onClick={() => setDraft({ name: r.suggested_name, instruction: r.description, trigger_kind: r.suggested_trigger_kind!, trigger: r.suggested_trigger ?? {}, trigger_summary: r.suggested_trigger_summary, autonomy_mode: "confirm" } as AssistWorkflowParsed)}>
                      Make it a workflow
                    </button>
                  )}
                </li>
              ))}
            </ul>
          </section>
        )}
        <section className="space-y-2">
          <h2 className="text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--w-ink-3)]">Start from</h2>
          <ul className="space-y-1">
            {starts.map((t) => <Start key={t.template_id} t={t} readOnly={readOnly} onPick={(d) => setDraft(d)} />)}
          </ul>
        </section>
      </aside>
    </div>
  );
}

function Describe({ onParsed }: { onParsed: (p: AssistWorkflowParsed) => void }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const go = async () => {
    if (!text.trim()) return;
    setBusy(true);
    setError(null);
    try {
      onParsed(await parseAssistWorkflow(text.trim()));
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <section className="space-y-3">
      <h2 className="text-[20px] font-semibold tracking-[-0.01em] text-[var(--w-ink)]">What should happen, and when?</h2>
      <form onSubmit={(e) => { e.preventDefault(); void go(); }} className="space-y-2">
        <textarea rows={3} value={text} onChange={(e) => setText(e.target.value)}
          placeholder="When a supplier emails a new ship date, update the PO's expected date in the Portal and tell the buyer."
          className="w-full resize-y rounded-[12px] border border-[var(--w-line-2)] bg-white px-4 py-3 text-[15px] leading-7 outline-none focus:border-[var(--w-accent)]" />
        <div className="flex items-center gap-3">
          <button type="submit" className="btn btn-primary" disabled={busy || !text.trim()}>{busy ? "Working it out" : "Set it up"}</button>
          {error && <span className="text-[13px] text-[var(--late)]">{error}</span>}
        </div>
      </form>
    </section>
  );
}

/** The workflow Assist made from your words: when, what, how much alone; a check of what the
 * trigger would catch; then save. */
function Shape({ draft, onSaved, onCancel }: { draft: AssistWorkflowParsed; onSaved: () => void; onCancel: () => void }) {
  const [name, setName] = useState(draft.name);
  const [what, setWhat] = useState(draft.instruction);
  const [mode, setMode] = useState<AssistWorkflowAutonomyMode>(draft.autonomy_mode ?? "confirm");
  const [check, setCheck] = useState<AssistWorkflowDryRunResult | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const body = { name, instruction: what, trigger_kind: draft.trigger_kind, trigger: draft.trigger, autonomy_mode: mode };
  const dry = async () => {
    setBusy("check");
    setError(null);
    try { setCheck(await dryRunAssistWorkflow(body)); } catch (e) { setError(plainError(e)); } finally { setBusy(null); }
  };
  const save = async () => {
    setBusy("save");
    setError(null);
    try { await createAssistWorkflow({ ...body, plain_text: what } as Parameters<typeof createAssistWorkflow>[0]); onSaved(); } catch (e) { setError(plainError(e)); } finally { setBusy(null); }
  };
  return (
    <section className="space-y-6 rounded-[14px] border border-[var(--w-line)] bg-white p-6 shadow-[0_1px_3px_rgba(20,20,15,0.06)]" data-testid="desk-workflow-shape">
      <input value={name} onChange={(e) => setName(e.target.value)} className="w-full border-0 bg-transparent p-0 text-[20px] font-semibold tracking-[-0.01em] text-[var(--w-ink)] outline-none" aria-label="Name" />
      <ol className="space-y-5">
        <Step n={1} title="When">
          <p className="text-[15px] leading-7 text-[var(--w-ink)]">{draft.trigger_summary}</p>
        </Step>
        <Step n={2} title="Assist does">
          <textarea rows={3} value={what} onChange={(e) => setWhat(e.target.value)} aria-label="What Assist does"
            className="w-full resize-y rounded-[8px] bg-[var(--desk)] px-3 py-2 text-[15px] leading-7 text-[var(--w-ink)] outline-none focus:bg-white focus:ring-1 focus:ring-[var(--w-line-2)]" />
        </Step>
        <Step n={3} title="On its own">
          <div className="flex flex-wrap gap-2" role="radiogroup" aria-label="How much Assist does alone">
            {MODES.map((m) => (
              <button key={m.value} type="button" role="radio" aria-checked={mode === m.value} onClick={() => setMode(m.value)}
                className={`rounded-[8px] border px-3 py-1.5 text-[14px] ${mode === m.value ? "border-[var(--w-accent)] bg-[color-mix(in_srgb,var(--w-accent)_8%,white)] font-medium text-[var(--w-ink)]" : "border-[var(--w-line-2)] text-[var(--w-ink-2)]"}`}>{m.label}</button>
            ))}
          </div>
          <p className="pt-2 text-[13px] text-[var(--w-ink-3)]">{MODES.find((m) => m.value === mode)?.says}</p>
        </Step>
      </ol>
      {check && (
        <div className="space-y-2 rounded-[10px] bg-[var(--desk)] p-4">
          <p className="text-[14px] font-medium text-[var(--w-ink)]">{check.summary || `${check.matched_count} recent matches.`}</p>
          {check.matches.length > 0 && (
            <ul className="space-y-1 text-[14px] leading-6 text-[var(--w-ink-2)]">
              {check.matches.slice(0, 6).map((m, i) => <li key={i}>{m.note}{m.detail ? <span className="text-[var(--w-ink-3)]"> · {m.detail}</span> : null}</li>)}
            </ul>
          )}
          {check.next_run_at && <p className="text-[13px] text-[var(--w-ink-3)]">Next run {new Date(check.next_run_at).toLocaleString("en-US", { weekday: "short", hour: "numeric", minute: "2-digit", timeZone: "America/New_York" })} ET</p>}
        </div>
      )}
      {error && <p className="text-[13px] text-[var(--late)]">{error}</p>}
      <div className="flex flex-wrap gap-2">
        <button type="button" className="btn" disabled={!!busy} onClick={() => void dry()}>{busy === "check" ? "Checking" : "What would it catch?"}</button>
        <button type="button" className="btn btn-primary" disabled={!!busy || !what.trim()} onClick={() => void save()}>{busy === "save" ? "Saving" : "Save the workflow"}</button>
        <button type="button" className="btn" onClick={onCancel}>Cancel</button>
      </div>
    </section>
  );
}

function Step({ n, title, children }: { n: number; title: string; children: React.ReactNode }) {
  return (
    <li className="grid grid-cols-[28px_1fr] gap-3">
      <span className="grid h-7 w-7 place-items-center rounded-full bg-[var(--desk)] text-[13px] font-semibold text-[var(--w-ink-2)]">{n}</span>
      <div className="space-y-1.5">
        <p className="text-[12px] font-semibold uppercase tracking-[0.06em] text-[var(--w-ink-3)]">{title}</p>
        {children}
      </div>
    </li>
  );
}

function Flow({ w, readOnly, onChanged, onJob }: { w: AssistWorkflow; readOnly: boolean; onChanged: () => void; onJob: (id: string) => void }) {
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const act = async (f: () => Promise<unknown>, done?: string) => {
    setBusy(true);
    setNote(null);
    try { await f(); if (done) setNote(done); onChanged(); } catch (e) { setNote(plainError(e)); } finally { setBusy(false); }
  };
  const last = w.runs?.[0];
  return (
    <li className="space-y-2 px-5 py-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="text-[15px] font-medium text-[var(--w-ink)]">{w.name}</p>
        <p className="text-[13px] text-[var(--w-ink-3)]">{w.status === "active" ? (w.autonomy_mode === "auto" ? "On, by itself" : w.autonomy_mode === "off" ? "Off" : "On, you confirm") : w.status === "paused" ? "Paused" : "Stopped"}</p>
      </div>
      <p className="text-[14px] leading-6 text-[var(--w-ink-2)]">{w.trigger_summary}. {w.instruction}</p>
      {last && <p className="text-[13px] text-[var(--w-ink-3)]">Last ran {ago((last as { started_at?: string }).started_at)}</p>}
      {w.last_error && <p className="text-[13px] text-[var(--late)]">{w.last_error}</p>}
      {!readOnly && (
        <div className="flex flex-wrap gap-2 pt-1">
          <button type="button" className="btn" disabled={busy} onClick={() => void act(async () => { const r = await runAssistWorkflow(w.workflow_id); onJob(r.job.job_id); }, "Started. It's in your Work queue.")}>Run now</button>
          {w.status === "active"
            ? <button type="button" className="btn" disabled={busy} onClick={() => void act(() => pauseAssistWorkflow(w.workflow_id))}>Pause</button>
            : <button type="button" className="btn" disabled={busy} onClick={() => void act(() => resumeAssistWorkflow(w.workflow_id))}>Turn on</button>}
          {w.autonomy_mode !== "confirm" && <button type="button" className="btn" disabled={busy} onClick={() => void act(() => updateAssistWorkflow(w.workflow_id, { autonomy_mode: "confirm" }))}>Ask me first</button>}
        </div>
      )}
      {note && <p className="text-[13px] text-[var(--w-ink-2)]">{note}</p>}
    </li>
  );
}

function Start({ t, readOnly, onPick }: { t: AssistWorkflowTemplate; readOnly: boolean; onPick: (d: AssistWorkflowParsed) => void }) {
  return (
    <li>
      <button type="button" disabled={readOnly} onClick={() => onPick({ name: t.name, instruction: t.instruction, trigger_kind: t.trigger_kind, trigger: t.trigger, trigger_summary: t.trigger_summary, autonomy_mode: "confirm" } as AssistWorkflowParsed)}
        className="w-full rounded-[8px] px-3 py-2 text-left hover:bg-white">
        <span className="block text-[14px] leading-5 text-[var(--w-ink)]">{t.name}</span>
        <span className="block pt-0.5 text-[12px] leading-4 text-[var(--w-ink-3)]">{t.trigger_summary}</span>
      </button>
    </li>
  );
}
