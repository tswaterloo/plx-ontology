"use client";

// The Workflows studio: a whole job Assist runs on its own, laid out as its four steps (when it
// runs, records in scope, what it prepares, who approves) across the full width. Click a step to edit
// it in the inspector; Save writes the workflow, "Test on live records" runs it now (it prepares the
// work and sends nothing), and the run history sits under the flow. Start from plain language, a
// template or a routine mined from how people already work. The original workflows view, with every
// card, job and routine action, stays one click away.
import { Bot, ChevronRight, Clock3, Filter, Loader2, Pause, Play, Plus, ShieldCheck, Sparkles, Square, Trash2, Zap } from "@/lib/icons";
import Link from "next/link";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useAuth } from "@/components/auth";
import { AssistWorkflowsView } from "@/components/autopilot/assist-workflows";
import { createAssistWorkflow, deleteAssistWorkflow, getAssistWorkflows, parseAssistWorkflow, pauseAssistWorkflow, peekFresh, peekSessionFresh, resumeAssistWorkflow, runAssistWorkflow, stopAssistWorkflow, updateAssistWorkflow, type AssistWorkflow, type AssistWorkflowActiveWindow, type AssistWorkflowAutonomyMode, type AssistWorkflowTriggerKind, type AssistWorkflows } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { humanizeIsoTimestamps } from "@/lib/format";
import { isInternalMcTemplate, isWorkflowAdmin, prepareWorkflowTemplates } from "@/lib/workflow-templates";
import { ago, at, useLoad } from "../../(main)/live";
import { GlassSelect, SlideSeg } from "../glass";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { pinToHome } from "@/lib/home-pins";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { useW } from "../shell";

type Draft = { id: string | null; name: string; instruction: string; kind: AssistWorkflowTriggerKind; trigger: Record<string, unknown>; summary: string; source: { template_id?: string; routine_id?: string; plain_text?: string }; mode?: AssistWorkflowAutonomyMode };
type Step = "trigger" | "scope" | "action" | "approval";
const WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"];
const EVENTS: [string, string][] = [
  ["custom", "Custom condition (describe anything)"],
  ["mail_from", "New mail from a sender"],
  ["teams_from", "New Teams message from a sender"],
  ["po_late", "A purchase order goes late"],
  ["mc_question", "A Mission Control question arrives"],
  ["qc_hold", "A batch goes on QC hold"],
  ["sales_order_created", "A new sales order is created"],
  ["shipment_posted", "A shipment is posted"],
  ["supplier_invoice_received", "A supplier invoice arrives"],
  ["invoice_overdue", "A customer invoice goes overdue"],
  ["receipt_posted", "A PO receipt is posted"],
  ["batch_released", "A production batch is released"],
  ["sharepoint_updated", "A SharePoint file is updated"],
  ["customer_change", "A customer's orders change"],
  ["metric_threshold", "A metric crosses a threshold"],
];
const CUSTOM_CHECK_CADENCE: [string, string][] = [
  ["1", "Check every hour"],
  ["4", "Check every 4 hours"],
  ["12", "Check twice a day"],
  ["24", "Check once a day"],
];
const COOLDOWNS: [string, string][] = [
  ["0", "No limit"],
  ["60", "At most once an hour"],
  ["240", "At most once every 4 hours"],
  ["720", "At most once every 12 hours"],
  ["1440", "At most once a day"],
];
const WINDOW_HOURS = Array.from({ length: 24 }, (_, h) => [`${String(h).padStart(2, "0")}:00`, `${h % 12 || 12} ${h < 12 ? "AM" : "PM"}`] as const);
const str = (v: unknown) => (typeof v === "string" ? v : "");
/** Off, Confirm or Auto as the workflow holds it (paused or stopped reads Off), Confirm when unset. */
export function modeOf(w: Pick<AssistWorkflow, "status" | "autonomy_mode"> | null | undefined, draftMode?: AssistWorkflowAutonomyMode): AssistWorkflowAutonomyMode {
  if (!w) return draftMode ?? "confirm";
  if (w.status !== "active" || w.autonomy_mode === "off") return "off";
  return w.autonomy_mode === "auto" ? "auto" : "confirm";
}
const APPROVAL: Record<AssistWorkflowAutonomyMode, { title: string; body: string }> = {
  confirm: { title: "You confirm every change", body: "Each email and system write waits for your confirmation." },
  auto: { title: "Auto: goes out without your click", body: "Within your limits; money and anything unclear still wait for you." },
  off: { title: "Off", body: "It does not run until you turn it back on." },
};
const hourLabel = (h: number) => `${h % 12 || 12} ${h < 12 ? "AM" : "PM"} ET`;

/** The trigger in words, from its fields (the server's own summary is used when it has one). */
function whenWords(d: Draft): string {
  const t = d.trigger;
  if (d.kind === "manual") return "When you press Run";
  if (d.kind === "event") {
    if (t.event === "custom") {
      const cond = str(t.condition).trim();
      return cond ? `When: ${cond}` : "Custom condition (describe what to watch)";
    }
    return EVENTS.find(([k]) => k === t.event)?.[1] ?? (d.summary || "On an event");
  }
  const cad = str(t.cadence) || "weekly", hour = Number(t.hour ?? 8);
  if (cad === "hourly") return "Every hour";
  if (cad === "weekly") return `Every ${str(t.weekday) ? str(t.weekday)[0].toUpperCase() + str(t.weekday).slice(1) : "week"} at ${hourLabel(hour)}`;
  if (cad === "monthly") return `Monthly on day ${Number(t.day ?? 1)} at ${hourLabel(hour)}`;
  return `${cad === "weekdays" ? "Every weekday" : "Every day"} at ${hourLabel(hour)}`;
}
function scopeWords(d: Draft): string {
  const t = d.trigger;
  if (d.kind === "event" && t.event === "custom") {
    const cond = str(t.condition).trim();
    return cond ? `Watches live records for: ${cond}` : "Watches whichever records your custom condition describes";
  }
  const parts = [
    str(t.sender) && `from ${str(t.sender)}`,
    str(t.subject) && `about “${str(t.subject)}”`,
    str(t.supplier) && `supplier ${str(t.supplier)}`,
    str(t.customer) && `customer ${str(t.customer)}`,
    str(t.product) && `product ${str(t.product)}`,
    str(t.folder) && `folder ${str(t.folder)}`,
    str(t.metric) && `metric ${str(t.metric)}`,
  ].filter(Boolean);
  if (parts.length) return parts.join(", ");
  if (t.event === "po_late") return "Every open late purchase order";
  if (t.event === "qc_hold") return "Every batch entering QC hold";
  if (t.event === "mc_question") return "Every incoming Mission Control question";
  if (t.event === "sales_order_created") return "Every new sales order";
  if (t.event === "shipment_posted") return "Every posted shipment";
  if (t.event === "supplier_invoice_received") return "Every new supplier invoice";
  if (t.event === "invoice_overdue") return "Every overdue customer invoice";
  if (t.event === "receipt_posted") return "Every posted PO receipt";
  if (t.event === "batch_released") return "Every released production batch";
  if (t.event === "sharepoint_updated") return "Every updated SharePoint file";
  if (t.event === "customer_change") return "Every customer order volume shift";
  if (t.event === "metric_threshold") return "Metric threshold across live records";
  return "What the instruction names, among records you may open";
}
const fromWf = (w: AssistWorkflow): Draft => ({ id: w.workflow_id, name: w.name, instruction: w.instruction, kind: w.trigger_kind, trigger: { ...(w.trigger ?? {}) }, summary: w.trigger_summary, source: {}, mode: modeOf(w) });

export function WorkflowStudio() {
  const { tell } = useW();
  const auth = useAuth();
  const me = auth.state.status === "signed-in" ? auth.state.me : null;
  const [readOnly, setReadOnly] = useState(false);
  useEffect(() => {
    setReadOnly(Boolean(viewingAs()));
    return onViewingAs(() => setReadOnly(Boolean(viewingAs())));
  }, []);
  const effectiveViewer = useMemo(
    () => (readOnly ? { owner: false, ops_reader: false, roles: [] } : me),
    [me, readOnly],
  );
  const adminViewer = isWorkflowAdmin(effectiveViewer);
  const readOnlyTip = readOnly ? "Read-only while viewing as someone else" : undefined;
  const data = useLoad(
    (s) => getAssistWorkflows(s),
    [],
    () => peekFresh?.<AssistWorkflows>("/api/assist/workflows") ?? peekSessionFresh?.<AssistWorkflows>("/api/assist/workflows", 30_000),
  );
  const [list, setList] = useState<AssistWorkflows | null>(() => data.data);
  useEffect(() => { if (data.data) setList(data.data); }, [data.data]);
  const [classic, setClassic] = useState<"studio" | "classic">("studio");
  const [side, setSide] = useState<"mine" | "templates" | "routines">("mine");
  const [sel, setSel] = useState<string | null>(null);
  const [draft, setDraft] = useState<Draft | null>(null);
  const autoPickedTemplateRef = useRef(false);
  const [step, setStep] = useState<Step>("trigger");
  const [plain, setPlain] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  useEffect(() => { setConfirmDelete(false); }, [sel, draft?.id]);
  const flows = useMemo(() => list?.workflows ?? [], [list]);
  const visibleTemplates = useMemo(
    () => (readOnly
      ? (list?.templates ?? []).filter((t) => !isInternalMcTemplate(t))
      : prepareWorkflowTemplates(list?.templates ?? [], effectiveViewer)),
    [list?.templates, effectiveViewer, readOnly],
  );
  const visibleEvents = useMemo(
    () => (adminViewer || draft?.trigger.event === "mc_question" ? EVENTS : EVENTS.filter(([k]) => k !== "mc_question")),
    [adminViewer, draft?.trigger.event],
  );
  // with no workflows of your own yet, the side opens on the templates (not an empty list)
  useEffect(() => { if (list && (list.workflows ?? []).length === 0) setSide("templates"); }, [list]);
  const current = flows.find((w) => w.workflow_id === sel) ?? null;
  // open on the requested ?workflow=<id>, else the first workflow; with none yet, lay out the first role-ranked template as an unsaved draft
  useEffect(() => {
    const firstTpl = visibleTemplates[0];
    if (draft && !sel && autoPickedTemplateRef.current && firstTpl && draft.source.template_id !== firstTpl.template_id) {
      setDraft({ id: null, name: firstTpl.name, instruction: firstTpl.instruction, kind: firstTpl.trigger_kind, trigger: { ...(firstTpl.trigger ?? {}) }, summary: firstTpl.trigger_summary, source: { template_id: firstTpl.template_id } });
      return;
    }
    if (draft || sel) return;
    const requested = typeof window !== "undefined" ? new URLSearchParams(window.location.search).get("workflow") : null;
    if (requested) {
      const hit = flows.find((w) => w.workflow_id === requested);
      if (hit) { autoPickedTemplateRef.current = false; setSel(hit.workflow_id); setDraft(fromWf(hit)); return; }
    }
    if (flows[0]) { autoPickedTemplateRef.current = false; setSel(flows[0].workflow_id); setDraft(fromWf(flows[0])); return; }
    if (firstTpl) {
      autoPickedTemplateRef.current = true;
      setDraft({ id: null, name: firstTpl.name, instruction: firstTpl.instruction, kind: firstTpl.trigger_kind, trigger: { ...(firstTpl.trigger ?? {}) }, summary: firstTpl.trigger_summary, source: { template_id: firstTpl.template_id } });
    }
  }, [flows, draft, sel, visibleTemplates]);
  const put = (w: AssistWorkflow) => setList((l) => (l ? { ...l, workflows: l.workflows.some((x) => x.workflow_id === w.workflow_id) ? l.workflows.map((x) => (x.workflow_id === w.workflow_id ? w : x)) : [w, ...l.workflows] } : l));
  const patch = (p: Partial<Draft>) => { autoPickedTemplateRef.current = false; setDraft((d) => (d ? { ...d, ...p } : d)); };
  const trig = (p: Record<string, unknown>) => { autoPickedTemplateRef.current = false; setDraft((d) => (d ? { ...d, trigger: { ...d.trigger, ...p } } : d)); };
  const dirty = !!draft && (!current || draft.name !== current.name || draft.instruction !== current.instruction || draft.kind !== current.trigger_kind || JSON.stringify(draft.trigger) !== JSON.stringify(current.trigger ?? {}));

  const run = useCallback(async (label: string, f: () => Promise<void>) => { setBusy(label); setProblem(null); try { await f(); } catch (e) { setProblem(plainError(e)); } finally { setBusy(null); } }, []);
  const fromWords = () => run("parse", async () => {
    const p = await parseAssistWorkflow(plain.trim());
    setSel(null); setDraft({ id: null, name: p.name, instruction: p.instruction, kind: p.trigger_kind, trigger: { ...(p.trigger ?? {}) }, summary: p.trigger_summary, source: { plain_text: plain.trim() } }); setStep("trigger");
  });
  const save = () => run("save", async () => {
    if (!draft) return;
    // the trigger is sent whole (cooldown and active hours ride in it); Off/Confirm/Auto is set on its own control, never reset by a save
    const body = { name: draft.name.trim() || "Untitled workflow", instruction: draft.instruction.trim(), trigger_kind: draft.kind, trigger: draft.trigger };
    const w = draft.id ? await updateAssistWorkflow(draft.id, body) : await createAssistWorkflow({ ...draft.source, ...body, autonomy_mode: draft.mode ?? "confirm" });
    put(w); setSel(w.workflow_id); setDraft(fromWf(w)); tell({ text: draft.id ? "Workflow saved" : "Workflow created. It runs on its trigger and every change waits for you." });
  });
  const test = () => run("test", async () => {
    if (!draft?.id) return;
    const r = await runAssistWorkflow(draft.id); put(r.workflow);
    tell({ text: "Running on live records now. Its work lands in Assist for you to approve; nothing is sent." });
  });
  /** Off / Confirm / Auto: an existing workflow changes at once (Off pauses it, on again resumes it). */
  const setMode = (next: AssistWorkflowAutonomyMode) => {
    if (!draft) return;
    if (!draft.id) { patch({ mode: next }); return; }
    void run("mode", async () => {
      let w = await updateAssistWorkflow(draft.id!, { autonomy_mode: next });
      if (next === "off" && w.status === "active") w = await pauseAssistWorkflow(draft.id!);
      else if (next !== "off" && w.status === "paused") w = await resumeAssistWorkflow(draft.id!);
      w = { ...w, autonomy_mode: next };
      put(w); setDraft((d) => (d ? { ...d, mode: next } : d));
    });
  };
  const mode = modeOf(current, draft?.mode);
  const win = (draft?.trigger.active_window && typeof draft.trigger.active_window === "object" ? draft.trigger.active_window : null) as AssistWorkflowActiveWindow | null;
  const setWin = (w: AssistWorkflowActiveWindow | null) => setDraft((d) => {
    if (!d) return d;
    const t = { ...d.trigger };
    if (w) t.active_window = { ...w, start_hour: Number((w.start ?? "08:00").slice(0, 2)), end_hour: Number((w.end ?? "17:00").slice(0, 2)) };
    else delete t.active_window;
    return { ...d, trigger: t };
  });
  const life = (what: "pause" | "resume" | "stop" | "delete") => run(what, async () => {
    if (!draft?.id) return;
    if (what === "delete") { await deleteAssistWorkflow(draft.id); setList((l) => (l ? { ...l, workflows: l.workflows.filter((x) => x.workflow_id !== draft.id) } : l)); setSel(null); setDraft(null); tell({ text: "Workflow deleted" }); return; }
    const w = what === "pause" ? await pauseAssistWorkflow(draft.id) : what === "resume" ? await resumeAssistWorkflow(draft.id) : await stopAssistWorkflow(draft.id);
    put(w); setDraft(fromWf(w));
  });

  if (classic === "classic") return (
    <div className="space-y-4">
      <SlideSeg label="View" value={classic} onChange={setClassic} options={[["studio", "Studio"], ["classic", "All workflow tools"]] as const} />
      <div className="card p-5"><AssistWorkflowsView /></div>
    </div>
  );

  const steps: { id: Step; icon: typeof Zap; kind: string; title: string; body: string; tone: string }[] = draft ? [
    { id: "trigger", icon: draft.kind === "event" ? Zap : draft.kind === "schedule" ? Clock3 : Play, kind: "When it runs", title: whenWords(draft), body: draft.kind === "event" ? "Listens for the event as it happens." : draft.kind === "schedule" ? "Runs on its schedule, in Eastern time." : "Runs each time you press Run.", tone: "assist" },
    { id: "scope", icon: Filter, kind: "Records in scope", title: scopeWords(draft), body: "Only records your account may open.", tone: "assist" },
    { id: "action", icon: Bot, kind: "What Assist prepares", title: draft.instruction.trim() ? draft.instruction.trim().split(/(?<=[.!?])\s/)[0] : "Say what Assist should prepare", body: "Drafts, checks and changes, from the records it read.", tone: "assist" },
    { id: "approval", icon: ShieldCheck, kind: "Who approves", title: APPROVAL[mode].title, body: APPROVAL[mode].body, tone: "assist" },
  ] : [];

  const triggersOff = list?.triggers === "off";
  return (
    <div className="studio">
      {list && list.triggers !== "on" && (
        <p className="col-span-full mb-2 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-well)] px-3.5 py-2.5 text-[13.5px] text-[var(--w-ink-2)]" role="status" data-testid="workflow-triggers-off">
          {triggersOff
            ? "Scheduled and event workflows are switched off on this server, so they don't run by themselves yet. Run now still works, and a run only prepares work for you to approve."
            : `Couldn't tell whether workflows run by themselves here${list.triggers_reason ? `: ${list.triggers_reason}` : ""}. Run now still works.`}
        </p>
      )}
      <aside className="studio-side max-xl:!static max-xl:!max-h-[240px] max-xl:overflow-y-auto max-xl:rounded-[14px] max-xl:border max-xl:border-[var(--w-line)] max-xl:bg-[var(--w-canvas)] max-xl:p-3">
        <SlideSeg small label="Show" value={side} onChange={setSide} options={[["mine", `Yours ${flows.length}`], ["templates", `Templates ${visibleTemplates.length}`], ["routines", `Mined ${list?.routines?.length ?? 0}`]] as const} />
        <div className="mt-3 flex items-center justify-between"><h2 className="t-sec">{side === "mine" ? "Your workflows" : side === "templates" ? "Templates" : "Mined routines"}</h2><button type="button" className="btn btn-sm" onClick={() => { autoPickedTemplateRef.current = false; setSel(null); setDraft({ id: null, name: "", instruction: "", kind: "manual", trigger: {}, summary: "", source: {} }); setStep("action"); }}><Plus className="size-4" />New</button></div>
        {data.loading && <div className="mt-3 space-y-2">{[0, 1, 2].map((k) => <div key={k} className="h-14 rounded-[12px] bg-[var(--w-well)]" />)}</div>}
        {data.error && <p className="mt-3 text-[15px] text-[var(--w-red)]">Workflows could not be read. <button className="underline" onClick={data.retry}>Try again</button></p>}
        {side === "mine" && <ul className="mt-3 space-y-1">
          {flows.map((w) => (
            <li key={w.workflow_id}><button type="button" aria-current={sel === w.workflow_id ? "true" : undefined} className="studio-item" onClick={() => { autoPickedTemplateRef.current = false; setSel(w.workflow_id); setDraft(fromWf(w)); setStep("trigger"); }}>
              <span className={`studio-dot s-${w.status}`} aria-hidden /><span className="min-w-0 flex-1"><span className="block truncate text-[15px] font-semibold">{w.name || "Untitled workflow"}</span><span className="block truncate text-[13px] text-[var(--w-ink-3)]">{w.status === "active" ? (triggersOff && w.trigger_kind !== "manual" ? "Won't run by itself yet (switched off here)" : w.next_run_at ? `Next ${at(w.next_run_at)}` : w.trigger_summary) : w.status === "paused" ? "Paused" : "Stopped"}{w.runs?.length ? `, ${w.runs.length} runs` : ""}</span></span>
            </button></li>
          ))}
          {!data.loading && flows.length === 0 && <li className="px-1 text-[14px] text-[var(--w-ink-2)]">No workflows yet. Describe one, or start from a template or a mined routine.</li>}
        </ul>}
        {side === "templates" && visibleTemplates.length > 0 && <><ul className="mt-3 space-y-1" data-testid="studio-templates">{visibleTemplates.map((t) => <li key={t.template_id}><button type="button" className="studio-item" onClick={() => { autoPickedTemplateRef.current = false; setSel(null); setDraft({ id: null, name: t.name, instruction: t.instruction, kind: t.trigger_kind, trigger: { ...(t.trigger ?? {}) }, summary: t.trigger_summary, source: { template_id: t.template_id } }); setStep("trigger"); }}><Sparkles className="mod-ico t-assist" strokeWidth={2} aria-hidden /><span className="min-w-0 flex-1"><span className="block truncate text-[14.5px] font-medium">{t.name}</span><span className="block truncate text-[13px] text-[var(--w-ink-3)]">{t.trigger_summary}</span></span></button></li>)}</ul></>}
        {side === "routines" && <p className="mt-1 text-[13px] text-[var(--w-ink-3)]">Found in how people already work: repeat it as a workflow.</p>}
        {side === "routines" && (list?.routines?.length ?? 0) > 0 && <><ul className="mt-3 space-y-1">{list!.routines.slice(0, 40).map((r) => <li key={r.routine_id}><button type="button" className="studio-item" onClick={() => { autoPickedTemplateRef.current = false; setSel(null); setDraft({ id: null, name: r.suggested_name, instruction: r.description, kind: (r.suggested_trigger_kind ?? "manual") as AssistWorkflowTriggerKind, trigger: { ...(r.suggested_trigger ?? {}) }, summary: r.suggested_trigger_summary, source: { routine_id: r.routine_id } }); setStep("trigger"); }}><Bot className="mod-ico t-ask" strokeWidth={2} aria-hidden /><span className="min-w-0 flex-1"><span className="block truncate text-[14.5px] font-medium">{r.suggested_name}</span><span className="block truncate text-[13px] text-[var(--w-ink-3)]">{r.suggested_trigger_summary}</span></span></button></li>)}</ul></>}
        <button type="button" className="mt-5 text-[14px] font-semibold text-[var(--w-accent)] hover:underline" onClick={() => setClassic("classic")}>All workflow tools<ChevronRight className="ml-0.5 inline size-4" /></button>
      </aside>

      <section className="studio-main min-w-0">
        <form className="card composer flex items-center gap-3 py-2 pr-2 pl-4" onSubmit={(e) => { e.preventDefault(); if (!readOnly && plain.trim()) void fromWords(); }}>
          <Sparkles className="size-5 shrink-0 text-[var(--t-assist)]" strokeWidth={2} />
          <label htmlFor="wf-plain" className="sr-only">Describe a workflow</label>
          <input id="wf-plain" value={plain} onChange={(e) => setPlain(e.target.value)} disabled={readOnly} placeholder="Every Monday at 8 AM, list late POs by supplier" className="h-11 min-w-0 flex-1 bg-transparent text-[16px] outline-none placeholder:text-[var(--w-ink-3)] disabled:opacity-60" />
          <button type="submit" className="btn btn-primary shrink-0" disabled={readOnly || !plain.trim() || busy === "parse"} title={readOnlyTip}>{busy === "parse" ? <Loader2 className="size-4 animate-spin" /> : null}Lay it out</button>
        </form>
        {problem && <p role="alert" className="mt-3 rounded-[12px] bg-[var(--w-red-tint)] px-4 py-2.5 text-[15px] text-[var(--w-red)]">{problem}</p>}
        {!draft ? <p className="t-read mt-8 text-[var(--w-ink-2)]">Pick a workflow on the left, or describe one above.</p> : (
          <>
            <div className="mt-5 flex flex-wrap items-center gap-3">
              <label className="min-w-[240px] flex-1"><span className="sr-only">Workflow name</span><input value={draft.name} onChange={(e) => patch({ name: e.target.value })} disabled={readOnly} placeholder="Name this workflow" className="studio-name" /></label>
              {current && <span className={`pill s-${current.status}`}>{current.status === "active" ? "Running" : current.status === "paused" ? "Paused" : "Stopped"}</span>}
              <button type="button" className="btn btn-sm disabled:opacity-50 disabled:cursor-not-allowed disabled:!bg-[var(--w-well)] disabled:!text-muted disabled:!shadow-none" onClick={test} disabled={readOnly || !!busy || dirty || !draft.id} title={readOnlyTip ?? (!draft.id ? "Create the workflow first, then dry-run it" : dirty ? "Save your changes first" : "Runs now on live records: prepares the work into Assist, sends nothing")}>{busy === "test" ? <Loader2 className="size-4 animate-spin" /> : <Play className="size-4" />}Dry run on live records</button>
              {draft.id && <button type="button" className="btn btn-quiet btn-sm" onClick={() => { if (pinToHome({ type: "workflow", workflow: draft.id!, title: draft.name || "Workflow" })) tell({ text: "Pinned. It shows on your Home." }); }}>Pin to Home</button>}
              {draft.id && (
                <SidebarPinButton
                  id={`workflow:${draft.id}`}
                  label={draft.name.trim() || "Workflow"}
                  href={`/assist?tab=workflows&workflow=${encodeURIComponent(draft.id)}`}
                  kind="workflow"
                  compact
                  testId="pin-workflow-sidebar"
                />
              )}
              {current?.status === "active" && <button type="button" className="btn btn-quiet btn-sm" onClick={() => life("pause")} disabled={readOnly || !!busy} title={readOnlyTip}><Pause className="size-4" />Pause</button>}
              {current?.status === "paused" && <button type="button" className="btn btn-quiet btn-sm" onClick={() => life("resume")} disabled={readOnly || !!busy} title={readOnlyTip}><Play className="size-4" />Resume</button>}
              {current && current.status !== "stopped" && <button type="button" className="btn btn-quiet btn-sm" onClick={() => life("stop")} disabled={readOnly || !!busy} title={readOnlyTip}><Square className="size-4" />Stop</button>}
              {draft.id && (confirmDelete ? (
                <span className="inline-flex items-center gap-1">
                  <button type="button" className="btn btn-sm !bg-[var(--w-red)] !text-white" onClick={() => { setConfirmDelete(false); void life("delete"); }} disabled={readOnly || !!busy} title={readOnlyTip}>Confirm delete</button>
                  <button type="button" className="btn btn-quiet btn-sm" onClick={() => setConfirmDelete(false)} disabled={!!busy}>Cancel</button>
                </span>
              ) : (
                <button type="button" className="btn btn-quiet btn-sm !text-[var(--w-red)]" onClick={() => setConfirmDelete(true)} disabled={readOnly || !!busy} title={readOnlyTip}><Trash2 className="size-4" />Delete</button>
              ))}
              <button type="button" className="btn btn-primary btn-sm" onClick={save} disabled={readOnly || !!busy || !draft.instruction.trim() || (draft.kind === "event" && draft.trigger.event === "custom" && !str(draft.trigger.condition).trim()) || (!!draft.id && !dirty)} title={readOnlyTip}>{busy === "save" ? <Loader2 className="size-4 animate-spin" /> : null}{draft.id ? "Save changes" : "Create workflow"}</button>
            </div>

            <div className="studio-flow"><div className="studio-canvas !items-stretch" role="list" aria-label="The workflow's steps">
              {steps.map((s, k) => (
                <div key={s.id} role="listitem" className="studio-cell flex items-stretch">
                  <button type="button" aria-pressed={step === s.id} className={`studio-node flex h-full w-full flex-col justify-between t-${s.tone}`} onClick={() => setStep(s.id)}>
                    <div>
                      <span className="flex items-center gap-2 text-[13px] font-semibold text-[var(--w-ink-2)]"><s.icon className="mod-ico" strokeWidth={2} aria-hidden />{s.kind}</span>
                      <span className="studio-title line-clamp-3">{s.title}</span>
                    </div>
                    <span className="mt-2 block text-[14px] leading-5 text-[var(--w-ink-2)]">{s.body}</span>
                  </button>
                  {k < steps.length - 1 && <span className="studio-link" aria-hidden />}
                </div>
              ))}
            </div></div>

            <div className="studio-grid">
              <section className="card p-5" aria-label="Edit this step">
                {step === "trigger" && (
                  <div className="space-y-4">
                    <h3 className="t-sec">When it runs</h3>
                    <SlideSeg label="Kind of trigger" value={draft.kind} onChange={(k) => patch({ kind: k, trigger: k === "schedule" ? { cadence: "weekly", weekday: "monday", hour: 8, minute: 0 } : k === "event" ? { event: "po_late" } : {} })} options={[["schedule", "On a schedule"], ["event", "When something happens"], ["manual", "When I press Run"]] as const} />
                    {draft.kind === "schedule" && (
                      <div className="flex flex-wrap items-center gap-2">
                        <GlassSelect
                          label="How often"
                          disabled={readOnly}
                          value={str(draft.trigger.cadence) || "weekly"}
                          onChange={(v) => trig({ cadence: v, ...(v === "hourly" ? { every_hours: 1 } : {}) })}
                          options={[["weekly", "Weekly"], ["weekdays", "Weekdays"], ["daily", "Daily"], ["monthly", "Monthly"], ["hourly", "Hourly"]] as const}
                        />
                        {str(draft.trigger.cadence) === "weekly" || !str(draft.trigger.cadence) ? (
                          <GlassSelect
                            label="Day"
                            disabled={readOnly}
                            value={str(draft.trigger.weekday) || "monday"}
                            onChange={(v) => trig({ weekday: v })}
                            options={WEEKDAYS.map((d) => [d, d[0].toUpperCase() + d.slice(1)] as const)}
                          />
                        ) : null}
                        {str(draft.trigger.cadence) === "monthly" && (
                          <GlassSelect
                            label="Day of the month"
                            disabled={readOnly}
                            value={String(draft.trigger.day ?? 1)}
                            onChange={(v) => trig({ day: Number(v) })}
                            options={Array.from({ length: 28 }, (_, i) => [String(i + 1), `Day ${i + 1}`] as const)}
                          />
                        )}
                        {str(draft.trigger.cadence) !== "hourly" && (
                          <GlassSelect
                            label="Time"
                            disabled={readOnly}
                            value={String(draft.trigger.hour ?? 8)}
                            onChange={(v) => trig({ hour: Number(v), minute: 0 })}
                            options={Array.from({ length: 24 }, (_, h) => [String(h), hourLabel(h)] as const)}
                          />
                        )}
                      </div>
                    )}
                    {draft.kind === "event" && (
                      <div className="space-y-3">
                        <div className="flex flex-wrap items-center gap-2">
                          <GlassSelect
                            label="Event"
                            disabled={readOnly}
                            value={str(draft.trigger.event) || "po_late"}
                            onChange={(v) =>
                              setDraft((d) =>
                                d
                                  ? {
                                      ...d,
                                      trigger:
                                        v === "custom"
                                          ? { event: "custom", condition: str(d.trigger.condition), check_every_hours: Number(d.trigger.check_every_hours ?? 1) }
                                          : { event: v },
                                    }
                                  : d,
                              )
                            }
                            options={visibleEvents}
                          />
                          {draft.trigger.event === "custom" && (
                            <GlassSelect
                              label="How often to check"
                              disabled={readOnly}
                              value={String(draft.trigger.check_every_hours ?? 1)}
                              onChange={(v) => trig({ check_every_hours: Number(v) })}
                              options={CUSTOM_CHECK_CADENCE}
                            />
                          )}
                        </div>
                        {draft.trigger.event === "custom" && (
                          <label className="block">
                            <span className="mb-1 block text-[13px] font-semibold text-[var(--w-ink-2)]">Describe what should trigger this workflow</span>
                            <textarea
                              rows={3}
                              disabled={readOnly}
                              value={str(draft.trigger.condition)}
                              onChange={(e) => trig({ condition: e.target.value })}
                              placeholder="e.g. When any SharePoint file in QCQA is updated, when a customer's monthly orders drop 20%, or when an email asks for a new quote"
                              className="studio-text"
                            />
                          </label>
                        )}
                      </div>
                    )}
                    {draft.kind !== "manual" && (
                      <div className="space-y-3 border-t border-[var(--w-line)] pt-3" data-testid="studio-limits">
                        {draft.kind === "event" && (
                          <GlassSelect
                            label="How often at most"
                            disabled={readOnly}
                            value={String(draft.trigger.cooldown_minutes ?? 0)}
                            onChange={(v) => { const n = Number(v); setDraft((d) => { if (!d) return d; const t = { ...d.trigger }; if (n > 0) t.cooldown_minutes = n; else delete t.cooldown_minutes; return { ...d, trigger: t }; }); }}
                            options={COOLDOWNS}
                          />
                        )}
                        <label className="flex items-center gap-2 text-[14px]">
                          <input type="checkbox" disabled={readOnly} checked={!!win} onChange={(e) => setWin(e.target.checked ? { days: WEEKDAYS.slice(0, 5), start: "08:00", end: "17:00" } : null)} data-testid="studio-window-toggle" />
                          Only during set hours
                        </label>
                        {win && (
                          <div className="flex flex-wrap items-center gap-2" data-testid="studio-window">
                            <GlassSelect label="From" disabled={readOnly} value={win.start ?? "08:00"} onChange={(v) => setWin({ ...win, start: v })} options={WINDOW_HOURS} />
                            <GlassSelect label="Until" disabled={readOnly} value={win.end ?? "17:00"} onChange={(v) => setWin({ ...win, end: v })} options={WINDOW_HOURS} />
                            <span className="flex flex-wrap gap-1" role="group" aria-label="Days">
                              {WEEKDAYS.map((d) => {
                                const on = (win.days ?? []).includes(d);
                                return <button key={d} type="button" disabled={readOnly} aria-pressed={on} onClick={() => setWin({ ...win, days: on ? (win.days ?? []).filter((x) => x !== d) : [...(win.days ?? []), d] })} className={`rounded-md border px-2 py-0.5 text-[12px] ${on ? "border-[var(--w-accent)] font-semibold" : "border-[var(--w-line)] text-[var(--w-ink-3)]"}`}>{d.slice(0, 3)}</button>;
                              })}
                            </span>
                          </div>
                        )}
                      </div>
                    )}
                    <p className="text-[14px] text-[var(--w-ink-2)]">{whenWords(draft)}.</p>
                  </div>
                )}
                {step === "scope" && (
                  <div className="space-y-4">
                    <h3 className="t-sec">Records in scope</h3>
                    {draft.kind === "event" && (draft.trigger.event === "mail_from" || draft.trigger.event === "teams_from") && <div className="grid gap-3 sm:grid-cols-2"><Field label={draft.trigger.event === "teams_from" ? "From (name)" : "From (address or domain)"} value={str(draft.trigger.sender)} on={(v) => trig({ sender: v })} /><Field label="Subject or topic contains" value={str(draft.trigger.subject)} on={(v) => trig({ subject: v })} /></div>}
                    {draft.kind === "event" && (draft.trigger.event === "po_late" || draft.trigger.event === "supplier_invoice_received" || draft.trigger.event === "receipt_posted") && <Field label="Only this supplier (optional)" value={str(draft.trigger.supplier)} on={(v) => trig({ supplier: v })} />}
                    {draft.kind === "event" && (draft.trigger.event === "sales_order_created" || draft.trigger.event === "shipment_posted" || draft.trigger.event === "invoice_overdue" || draft.trigger.event === "customer_change") && <Field label="Only this customer (optional)" value={str(draft.trigger.customer)} on={(v) => trig({ customer: v })} />}
                    {draft.kind === "event" && (draft.trigger.event === "qc_hold" || draft.trigger.event === "batch_released") && <Field label="Only this product (optional)" value={str(draft.trigger.product)} on={(v) => trig({ product: v })} />}
                    {draft.kind === "event" && draft.trigger.event === "sharepoint_updated" && <Field label="Folder, site, or file name contains (optional)" value={str(draft.trigger.folder)} on={(v) => trig({ folder: v })} />}
                    {draft.kind === "event" && draft.trigger.event === "metric_threshold" && <div className="grid gap-3 sm:grid-cols-2"><Field label="Metric name (e.g. overdue_ar, late_pos)" value={str(draft.trigger.metric)} on={(v) => trig({ metric: v })} /><Field label="Threshold (optional)" value={str(draft.trigger.threshold)} on={(v) => trig({ threshold: v })} /></div>}
                    {draft.kind === "event" && draft.trigger.event === "custom" && <Field label="Custom condition" value={str(draft.trigger.condition)} on={(v) => trig({ condition: v })} />}
                    {(draft.kind !== "event" || draft.trigger.event === "mc_question") && <p className="text-[15px] text-[var(--w-ink-2)]">It reads what the instruction names. Narrow it in the instruction (for example “only Croda POs”).</p>}
                    <p className="text-[14px] text-[var(--w-ink-3)]">It only reads records your account may open, the same as Ask.</p>
                  </div>
                )}
                {step === "action" && (
                  <div className="space-y-3">
                    <h3 className="t-sec">What Assist prepares</h3>
                    <label className="block"><span className="sr-only">Instruction</span><textarea value={draft.instruction} onChange={(e) => patch({ instruction: e.target.value })} rows={6} placeholder="Draft a chase email to each supplier with POs more than two weeks late, grouped by supplier, with the PO numbers and promised dates." className="studio-text" /></label>
                    <p className="text-[14px] text-[var(--w-ink-3)]">Plain language. It can read mail, Teams, the Portal, Business Central, Sage and SharePoint, and prepare emails, Teams replies, Excel files and system changes.</p>
                  </div>
                )}
                {step === "approval" && (
                  <div className="space-y-3">
                    <h3 className="t-sec">Who approves</h3>
                    <SlideSeg label="Off, Confirm or Auto" value={mode} onChange={(m) => { if (!readOnly) setMode(m); }} options={[["off", "Off"], ["confirm", "Confirm"], ["auto", "Auto"]] as const} />
                    <p className="t-read" data-testid="studio-approval">{APPROVAL[mode].title}. {APPROVAL[mode].body}</p>
                    <p className="text-[14px] text-[var(--w-ink-3)]">Confirm: every email and system change waits for you in Assist. Auto: it goes out without your click; money and anything unclear always wait.</p>
                  </div>
                )}
              </section>

              <section className="card p-5" aria-label="Runs">
                <div className="flex items-baseline justify-between"><h3 className="t-sec">Runs</h3>{current?.last_fired_at && <span className="t-meta">Last {ago(current.last_fired_at)}</span>}</div>
                {current?.last_error && <p className="mt-2 rounded-[10px] bg-[var(--w-amber-tint)] px-3 py-2 text-[14px] text-[var(--w-amber)]">Last error: {humanizeIsoTimestamps(current.last_error)}</p>}
                {!current?.runs?.length ? <p className="mt-3 text-[15px] text-[var(--w-ink-2)]">{draft.id ? "No runs yet. Test it on live records to see what it prepares." : "Create the workflow to run it."}</p> : (
                  <ul className="mt-3 divide-y divide-[var(--w-line)]">
                    {current.runs.slice(0, 12).map((r) => (
                      <li key={r.job_id} className="flex items-center gap-3 py-2.5">
                        <span className={`studio-dot ${r.job?.status === "failed" ? "s-stopped" : r.job && (r.job.status === "running" || r.job.status === "queued") ? "s-paused" : "s-active"}`} aria-hidden />
                        <span className="min-w-0 flex-1"><span className="block truncate text-[15px] font-medium">{r.kind === "run_now" ? "Run by hand" : humanizeIsoTimestamps(r.trigger_note || "Fired on its trigger")}</span><span className="block text-[13px] text-[var(--w-ink-3)]">{at(r.triggered_at)}{r.job ? `, ${r.job.status === "finished" ? "finished" : r.job.status === "failed" ? "did not finish" : "working"}` : ""}</span></span>
                        <Link href={`/assist?job=${r.job_id}`} className="text-[14px] font-semibold text-[var(--w-accent)] hover:underline">Open</Link>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
            </div>
          </>
        )}
      </section>
    </div>
  );
}

function Field({ label, value, on }: { label: string; value: string; on: (v: string) => void }) {
  return <label className="block"><span className="mb-1 block text-[13px] font-semibold text-[var(--w-ink-2)]">{label}</span><input value={value} onChange={(e) => on(e.target.value)} className="studio-input" /></label>;
}
