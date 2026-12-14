"use client";

import { Bell, Inbox as InboxIcon, Plus, RotateCcw, Search, Sparkles, X } from "@/lib/icons";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useCallback, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { Dialog } from "radix-ui";
import { askPanel, getAssistWorkflows } from "@/lib/api";
import { viewingAs } from "@/lib/view-as";
import type { InsightInfo } from "@/lib/types";
import type { CreateInsightChartChoice } from "@/components/insights/create-insight-modal";
import { useLoad } from "../(main)/live";
import {
  MODULES,
  NEEDS_ORDER,
  PRESET_LABEL,
  PRESETS,
  SECTION_LABEL,
  SECTIONS,
  shortInsightTitle as short,
  useHomeLayout,
  type Mod,
  type ModType,
  type Preset,
} from "./home-modules";
import { useW } from "./shell";
import { GlassSelect, SlideSeg, useGlass } from "./glass";

type LayoutApi = ReturnType<typeof useHomeLayout>;

export function EditBar({
  lay,
  start,
  learned,
  onAdd,
  onDone,
}: {
  lay: LayoutApi;
  start: Preset;
  learned: string | null;
  onAdd: () => void;
  onDone: () => void;
}) {
  const glass = useGlass<HTMLDivElement>({ bezel: 14, depth: 28, blur: 8, dispersion: 0.12 });
  const bar = (
    <div ref={glass} className="edit-bar glass" role="toolbar" aria-label="Customize Home">
      <span className="pl-2 text-[15px] font-semibold" title={learned ?? undefined}>Customizing</span>
      <div className="flex items-center gap-2 text-[14px] text-[var(--w-ink-2)]">
        <span>Start from</span>
        <GlassSelect
          label="Start from"
          dropUp
          value={lay.l.preset}
          onChange={(v) => lay.usePreset(v as Preset)}
          options={PRESETS.map((p) => [p, `${PRESET_LABEL[p]}${!learned && p === start ? " (your role)" : ""}`] as const)}
        />
      </div>
      <button type="button" className="btn btn-sm" onClick={onAdd}><Plus className="size-4" />Add</button>
      <button type="button" className="btn btn-quiet btn-sm" onClick={lay.reset} title="Go back to your starting Home"><RotateCcw className="size-4" />Reset</button>
      <button type="button" className="btn btn-primary btn-sm" onClick={onDone}>Done</button>
    </div>
  );
  return typeof document !== "undefined" ? createPortal(<div data-dir="w">{bar}</div>, document.body) : bar;
}

const HOME_AI_IDEAS = [
  "Open PO value by supplier",
  "Overdue AR by customer",
  "Late POs by supplier",
  "Monthly revenue in USD",
] as const;

type HomeBuilderShape = "auto" | "bar" | "table" | "kpi" | "alert" | "switch";
const HOME_BUILDER_SHAPES: readonly { id: HomeBuilderShape; label: string }[] = [
  { id: "auto", label: "Auto" },
  { id: "bar", label: "Chart" },
  { id: "table", label: "Table" },
  { id: "kpi", label: "KPI" },
  { id: "alert", label: "Live Alert" },
  { id: "switch", label: "Custom AI Switch" },
];

export function Gallery({
  open,
  onClose,
  lay,
  catalog,
  onStartCreate,
  onStartAlert,
}: {
  open: boolean;
  onClose: () => void;
  lay: LayoutApi;
  catalog: InsightInfo[];
  onStartCreate: (spec: { mode: "measure" | "custom"; prompt: string; chartKind?: CreateInsightChartChoice }) => void;
  onStartAlert: (seed: string) => void;
}) {
  const router = useRouter();
  const [q, setQ] = useState("");
  const [aiAsk, setAiAsk] = useState("");
  const [shape, setShape] = useState<HomeBuilderShape>("auto");
  const [tab, setTab] = useState<"metrics" | "workflows" | "basics">("metrics");
  const customSwitches = useLoad(
    (s) => (open && !viewingAs() ? getAssistWorkflows(s) : (Promise.resolve({ status: "ok", reason: "", workflows: [], templates: [], routines: [] }) as ReturnType<typeof getAssistWorkflows>)),
    [open],
  );
  const mySwitches = useMemo(() => (customSwitches.data?.workflows ?? []).filter((w) => w.status !== "stopped"), [customSwitches.data]);
  const { tell } = useW();
  const has = (t: ModType) => lay.l.mods.some((m) => m.type === t);
  const found = useMemo(() => { const w = q.trim().toLowerCase(); return (w ? catalog.filter((it) => `${it.title} ${(it as InsightInfo & { group?: string }).group ?? ""}`.toLowerCase().includes(w)) : catalog).slice(0, 60); }, [q, catalog]);
  const add = useCallback((m: Omit<Mod, "key">, what: string) => {
    lay.add(m);
    tell({ text: `${what} added to Home` });
    if (m.type === "late") void askPanel("late_purchase_orders").catch(() => tell({ text: "The late purchase orders could not be asked just now; press Ask on the card." }));
  }, [lay, tell]);
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });
  const openBuilder = (prompt: string, mode: "measure" | "custom" = "custom", chosenShape: HomeBuilderShape = shape) => {
    if (chosenShape === "alert") {
      onStartAlert(prompt);
      return;
    }
    if (chosenShape === "switch") {
      onClose();
      router.push("/assist?tab=workflows");
      return;
    }
    onStartCreate({ mode, prompt, chartKind: chosenShape });
  };
  return (
    <Dialog.Root open={open} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content ref={glass} data-dir="w" className="wn glass sheet fixed inset-y-3 right-3 z-50 flex w-[520px] max-w-[calc(100%-24px)] flex-col overflow-clip rounded-[var(--r-sheet)]">
          <div className="flex items-center justify-between px-6 pt-5 pb-3"><Dialog.Title className="t-page">Add to Home</Dialog.Title><Dialog.Close aria-label="Close" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close></div>
          <Dialog.Description className="sr-only">Describe any custom metric, chart, table, or alert to build for Home, or pick from live metrics, workflows, and desk modules.</Dialog.Description>
          <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-6 pb-6">
            <section className="card space-y-3 p-4">
              <div className="flex items-start gap-2.5">
                <Sparkles className="mt-0.5 size-4 shrink-0 text-[var(--w-accent)]" aria-hidden />
                <div className="min-w-0 flex-1">
                  <h3 className="text-[15px] font-semibold">Build anything for your Home</h3>
                  <p className="mt-0.5 text-[13px] leading-[18px] text-[var(--w-ink-2)]">Pick an output shape or type anything in plain English; it runs live on your real data.</p>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Preferred output shape" data-testid="home-builder-shapes">
                {HOME_BUILDER_SHAPES.map((opt) => {
                  const active = shape === opt.id;
                  return (
                    <button
                      key={opt.id}
                      type="button"
                      aria-pressed={active}
                      data-testid={`home-builder-shape-${opt.id}`}
                      onClick={() => setShape(opt.id)}
                      className={`h-7 rounded-md border px-2 text-[12px] font-medium transition-colors cursor-pointer ${
                        active
                          ? "border-[var(--w-accent)] bg-[var(--w-accent-tint)] text-[var(--w-accent)]"
                          : "border-[var(--w-line)] bg-[var(--w-canvas)] text-[var(--w-ink-2)] hover:border-[var(--w-line-2)] hover:text-[var(--w-ink)]"
                      }`}
                    >
                      {opt.label}
                    </button>
                  );
                })}
              </div>
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  openBuilder(aiAsk.trim(), "custom", shape);
                }}
                className="flex items-center gap-2 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-1.5 pl-3"
              >
                <input
                  value={aiAsk}
                  onChange={(e) => setAiAsk(e.target.value)}
                  placeholder={
                    shape === "alert"
                      ? "e.g. Alert me when overdue AR crosses 50,000..."
                      : shape === "switch"
                        ? "e.g. Chase any PO more than 10 days late..."
                        : "e.g. Late POs by supplier, USD revenue, overdue AR..."
                  }
                  aria-label="Describe what to add to Home"
                  className="min-w-0 flex-1 bg-transparent text-[14px] outline-none placeholder:text-[var(--w-ink-3)]"
                />
                <button type="submit" className="btn btn-primary btn-sm shrink-0">
                  {shape === "alert" ? "Set alert" : shape === "switch" ? "Create switch" : "Create"}
                </button>
              </form>
              <div className="flex flex-wrap items-center gap-1.5">
                {HOME_AI_IDEAS.map((idea) => (
                  <button
                    key={idea}
                    type="button"
                    onClick={() => openBuilder(idea, "custom", shape === "alert" || shape === "switch" ? "auto" : shape)}
                    className="rounded-md border border-[var(--w-line)] bg-[var(--w-canvas)] px-2 py-1 text-[12px] text-[var(--w-ink-2)] transition-colors hover:border-[var(--w-line-2)] hover:text-[var(--w-ink)] cursor-pointer"
                  >
                    {idea}
                  </button>
                ))}
              </div>
            </section>

            <SlideSeg
              small
              label="Catalog section"
              value={tab}
              onChange={setTab}
              options={[["metrics", `Metrics & lists (${catalog.length})`], ["workflows", "Workflows & queues"], ["basics", "Desk basics"]] as const}
            />

            {tab === "metrics" && (
              <section className="space-y-3">
                <label className="flex h-10 items-center gap-2 rounded-[10px] bg-[var(--w-canvas)] px-3 shadow-[var(--w-shadow-1)]"><Search className="size-4 text-[var(--w-ink-3)]" /><span className="sr-only">Find a metric</span><input value={q} onChange={(e) => setQ(e.target.value)} placeholder="Filter 76+ metrics, charts, and lists..." className="min-w-0 flex-1 bg-transparent text-[14px] outline-none" /></label>
                <ul className="card overflow-hidden">
                  {found.map((it, i) => (
                    <li key={it.id} className={`flex items-center gap-3 px-4 py-2.5 ${i ? "border-t border-[var(--w-line)]" : ""}`}>
                      <span className="min-w-0 flex-1"><span className="line-clamp-2 block text-[14px] leading-5 font-medium">{short(it.title)}</span><span className="block text-[12.5px] text-[var(--w-ink-3)]">{short((it as InsightInfo & { group?: string }).group ?? "Metrics")}</span></span>
                      <button type="button" className="btn btn-quiet btn-sm shrink-0 !px-2" aria-label={`Set an alert on ${short(it.title)}`} title="Set an alert" onClick={() => onStartAlert(it.title)}><Bell className="size-4" /></button>
                      {/^measure_/.test(it.id) ? <button type="button" className="btn btn-sm shrink-0" onClick={() => add({ type: "kpi", size: "s", insight: it.id }, short(it.title))}>Add tile</button> : <button type="button" className="btn btn-sm shrink-0" onClick={() => add({ type: "insight", size: "m", insight: it.id }, short(it.title).replace(/:.*$/, ""))}>Add list</button>}
                    </li>
                  ))}
                  {found.length === 0 && (
                    <li className="flex items-center justify-between gap-3 px-4 py-3 text-[14px] text-[var(--w-ink-2)]">
                      <span>{catalog.length ? "Not in the standard catalog yet." : "Reading your metrics..."}</span>
                      {q.trim() && (
                        <button type="button" className="btn btn-primary btn-sm shrink-0" onClick={() => openBuilder(q.trim(), "custom")}>Build with AI</button>
                      )}
                    </li>
                  )}
                </ul>
              </section>
            )}

            {tab === "workflows" && (
              <section className="space-y-4">
                <div>
                  <div className="flex items-center justify-between gap-2">
                    <h3 className="t-sec">Your routines</h3>
                    <Link href="/assist?tab=workflows" prefetch={false} onClick={onClose} className="btn btn-primary btn-sm">
                      <Sparkles className="size-3.5" aria-hidden />
                      Make a routine
                    </Link>
                  </div>
                  <p className="mt-1 text-[13px] text-[var(--w-ink-2)]">Put one of your Assist routines on Home to see when it runs and what it did.</p>
                  {mySwitches.length > 0 ? (
                    <ul className="card mt-2.5 overflow-hidden">
                      {mySwitches.map((sw, i) => (
                        <li key={sw.workflow_id} className={`flex items-center gap-3 px-4 py-2.5 ${i ? "border-t border-[var(--w-line)]" : ""}`}>
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-[14px] font-medium">{sw.name}</span>
                            <span className="block truncate text-[12.5px] text-[var(--w-ink-3)]">{sw.trigger_summary}</span>
                          </span>
                          <button
                            type="button"
                            className="btn btn-sm shrink-0"
                            onClick={() => add({ type: "workflow", size: "m", workflow: sw.workflow_id, title: sw.name }, sw.name)}
                          >
                            Pin to Home
                          </button>
                        </li>
                      ))}
                    </ul>
                  ) : (
                    <p className="mt-2 text-[13px] text-[var(--w-ink-3)]">No custom switches yet. Create one from plain English in Assist.</p>
                  )}
                </div>
                <div>
                  <h3 className="t-sec">Focused queues</h3>
                  <p className="mt-0.5 text-[13px] text-[var(--w-ink-2)]">Pin any single queue directly onto Home so you can work it in place.</p>
                  <div className="mt-2.5 flex flex-wrap gap-2">
                    {SECTIONS.map((sec) => <button key={sec} type="button" className="btn btn-sm" onClick={() => add({ type: "needs", size: "m", sections: [sec] }, SECTION_LABEL[sec])}><Plus className="size-4" />{SECTION_LABEL[sec]}</button>)}
                  </div>
                </div>
                <div>
                  <h3 className="t-sec">Assist &amp; live workflows</h3>
                  <p className="mt-0.5 text-[13px] text-[var(--w-ink-2)]">Pin a live filtered inbox or open the full Workflow Studio.</p>
                  <div className="mt-2.5 flex flex-wrap gap-2">
                    <button type="button" className="btn btn-sm" onClick={() => add({ type: "assist-view", size: "m", title: "Assist inbox" }, "Assist inbox")}><InboxIcon className="size-4" />Assist view</button>
                    <Link href="/assist?tab=workflows" prefetch={false} onClick={onClose} className="btn btn-quiet btn-sm">Open Workflow Studio</Link>
                  </div>
                </div>
              </section>
            )}

            {tab === "basics" && (
              <section>
                <div className="grid grid-cols-2 gap-2.5">
                  {MODULES.map((d) => {
                    const already = has(d.type);
                    return (
                      <div key={d.type} className="card flex flex-col justify-between gap-3 p-3.5">
                        <div>
                          <div className="flex items-center justify-between gap-2">
                            <span className="text-[14px] font-semibold">{d.title}</span>
                            {already && <span className="text-[11px] font-medium text-[var(--w-green)]">On Home</span>}
                          </div>
                          <p className="mt-1 text-[12.5px] leading-[17px] text-[var(--w-ink-2)]">{d.about}</p>
                        </div>
                        <button type="button" className="btn btn-sm self-start" onClick={() => add({ type: d.type, size: d.size, ...(d.type === "needs" ? { sections: NEEDS_ORDER[lay.l.preset] } : {}) }, d.title)}>{already ? "Add another" : "Add"}</button>
                      </div>
                    );
                  })}
                </div>
              </section>
            )}
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
