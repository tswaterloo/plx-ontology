"use client";

// Assist: 4 primary work queues (Ready for you [default], Inbox & Tasks, Working, History)
// with a desktop side-by-side master-detail split pane (mobile slide-over sheet), zero duplicate
// items across tabs, inline draft editing, 1-click Undo, and 2 secondary controls (Automations,
// Memory). Legacy ?tab= and ?show= query parameters remain 100% compatible.
import {
  Activity,
  ArrowUp,
  ArrowUpRight,
  BookMarked,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Copy,
  Lightbulb,
  Loader2,
  Mail,
  Repeat,
  RotateCcw,
  Search,
  Send,
  SlidersHorizontal,
  Trash2,
  Workflow,
  X,
} from "@/lib/icons";
import dynamic from "next/dynamic";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ActionDialog } from "@/components/card-actions";
import { FeedNote } from "@/components/feed-note";
import { suggestionHeadline } from "@/components/proactive-suggestions";
import { LoadProblem, StaleNote } from "@/components/ui/notice";
import { SafeBoundary } from "@/components/ui/safe-boundary";
import { Pending } from "@/components/ui/skeleton";
import { SidebarPinButton } from "@/components/ui/sidebar-pin-button";
import { StoredAge } from "@/components/ui/stored-age";
import { splitAddresses, type Preset } from "@/lib/actions";
import {
  createAssistWorkflow,
  getActionsLog,
  getAutopilot,
  getRecurring,
  getTeamsConnection,
  getWorkLog,
  prefetchAssistTab,
  reopenAutopilotItem,
  workLogPath,
  type AssistJob,
  type PreparedItem,
} from "@/lib/api";
import { assistItemPortPayload, peekAssistPort, portToAsk } from "@/lib/ask-port";
import { NO_FILTERS } from "@/lib/autopilot";
import { noticeKind, plainError } from "@/lib/errors";
import { formatPersonName, objectHref, safeHref } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import { useStaleRefresh } from "@/lib/stale-refresh";
import type { ActionsLog, AutopilotArea, CardActionOffer, ProactiveSuggestion, SuggestionDraft, WorkLogPage } from "@/lib/types";
import { useRead } from "@/lib/use-read";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { at } from "../../(main)/live";
import {
  itemTitle,
  jobTitle,
  readyCount,
  useAssist,
  useMe,
  type ActedStatus,
  type Sel,
} from "../../_core/data";
import type { ItemDecisionMeta } from "../../_core/run";
import { startJob } from "../../_core/search";
import { itemTrail, jobTrail } from "../../_core/trail";
import { Item, Piece, Rich, Trail } from "../parts";
import { useW, Who } from "../shell";
import { Glass, LiquidGlidePill, PageBar, SlideSeg, useGlass } from "../glass";
import { rowOf, Triage, type TRow } from "./triage";
import { PreparedFeedback } from "@/components/autopilot/prepared-feedback";
import { Dialog } from "radix-ui";

const loadAuditView = () => import("@/components/autopilot/audit");
const loadAutopilotView = () => import("@/components/autopilot/area");
const loadAssistMemoryView = () => import("@/components/autopilot/memory-tab");
const loadAutopilotScorecard = () => import("@/components/autopilot-scorecard");
const loadTimeSaved = () => import("@/components/time-saved");
const loadWorkLogRow = () => import("@/components/work-log");
const loadWorkflowStudio = () => import("./studio");

const AuditView = dynamic(() => loadAuditView().then((m) => m.AuditView));
const AutopilotView = dynamic(() => loadAutopilotView().then((m) => m.AutopilotView));
const AssistMemoryView = dynamic(() => loadAssistMemoryView().then((m) => m.AssistMemoryView));
const AutopilotScorecardPanel = dynamic(() => loadAutopilotScorecard().then((m) => m.AutopilotScorecardPanel));
const TimeSavedPanel = dynamic(() => loadTimeSaved().then((m) => m.TimeSavedPanel));
const WorkLogRow = dynamic(() => loadWorkLogRow().then((m) => m.WorkLogRow));
const WorkflowStudio = dynamic(() => loadWorkflowStudio().then((m) => m.WorkflowStudio));

export type PrimaryTab = "ready" | "inbox" | "working" | "history";
export type ToolTab = "automations" | "memory";
export type Tab = PrimaryTab | ToolTab;
export type ReadySub = "all" | "drafts" | "suggestions";
export type HistorySub = "all" | "completed" | "snoozed" | "dismissed" | "activity";
export type AutomationsSub = "switches" | "workflows";

const TOOLS: ToolTab[] = ["automations", "memory"];

/** Normalize any current or legacy ?tab= / ?show= / ?sub= parameter into the consolidated 4+2 tab layout. */
export function resolveAssistTabParam(
  tabParam: string | null | undefined,
  showParam?: string | null | undefined,
  subParam?: string | null | undefined,
): { tab: Tab; readySub?: ReadySub; historySub?: HistorySub; autoSub?: AutomationsSub } {
  const raw = (tabParam || showParam || "").trim().toLowerCase();
  const sub = (subParam || "").trim().toLowerCase();
  if (!raw || raw === "ready" || raw === "overview" || raw === "everything" || raw === "prepared" || raw === "queue") {
    return { tab: "ready" };
  }
  if (raw === "suggestions") {
    return { tab: "ready", readySub: "suggestions" };
  }
  if (raw === "inbox" || raw === "replies" || raw === "messages" || raw === "tasks") {
    return { tab: "inbox" };
  }
  if (raw === "working") {
    return { tab: "working" };
  }
  if (raw === "history" || raw === "done") {
    return { tab: "history" };
  }
  if (raw === "log") {
    return { tab: "history", historySub: "activity" };
  }
  if (raw === "workflows" || raw === "routines") {
    return { tab: "automations", autoSub: "workflows" };
  }
  if (raw === "switches") {
    return { tab: "automations", autoSub: "switches" };
  }
  if (raw === "automations") {
    if (sub === "workflows" || sub === "routines") return { tab: "automations", autoSub: "workflows" };
    if (sub === "switches") return { tab: "automations", autoSub: "switches" };
    return { tab: "automations" };
  }
  if (raw === "memory") {
    return { tab: "memory" };
  }
  return { tab: "ready" };
}

function warmAssistToolTab(k: Tab): void {
  prefetchAssistTab?.(k);
  if (k === "automations") {
    void loadAutopilotView();
    void loadWorkflowStudio();
  } else if (k === "memory") {
    void loadAssistMemoryView();
  } else if (k === "history") {
    void loadWorkLogRow();
    void loadAutopilotScorecard();
    void loadTimeSaved();
    void loadAuditView();
  }
}

function useIsDesktop(): boolean {
  const [desktop, setDesktop] = useState(true);
  useEffect(() => {
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    const mql = window.matchMedia("(min-width: 1024px)");
    const sync = () => setDesktop(mql.matches);
    sync();
    mql.addEventListener?.("change", sync);
    return () => mql.removeEventListener?.("change", sync);
  }, []);
  return desktop;
}

export function jobStatusLabel(job: Pick<AssistJob, "status" | "pieces">): string {
  const s = (job.status ?? "").trim().toLowerCase();
  if (s === "queued" || s === "running" || s === "working" || s === "in_progress") return "Working";
  if (s === "failed" || s === "error") return "Did not finish";
  if (s === "cancelled" || s === "canceled" || s === "stopped") return "Stopped";
  if (readyCount(job as AssistJob) > 0) return "Ready for your approval";
  return "Completed";
}

function WAssistInner() {
  const { tell } = useW();
  const isDesktop = useIsDesktop();
  const searchParams = useSearchParams();
  const [readOnly, setReadOnly] = useState(false);
  useEffect(() => {
    setReadOnly(Boolean(viewingAs()));
    return onViewingAs(() => setReadOnly(Boolean(viewingAs())));
  }, []);
  const readOnlyTip = readOnly ? "Read-only while viewing as someone else" : undefined;

  const jobParam = searchParams.get("job");
  const itemParam = searchParams.get("item");
  const newParam = searchParams.get("new");
  const showParam = searchParams.get("show");
  const tabParam = searchParams.get("tab");
  const subParam = searchParams.get("sub");
  const portParam = searchParams.get("port");

  const initialResolved = resolveAssistTabParam(tabParam, showParam, subParam);
  const [tab, setTabState] = useState<Tab>(initialResolved.tab);
  const [readySub, setReadySub] = useState<ReadySub>(initialResolved.readySub ?? "all");
  const [historySub, setHistorySub] = useState<HistorySub>(initialResolved.historySub ?? "all");
  const [autoSub, setAutoSub] = useState<AutomationsSub>(initialResolved.autoSub ?? "switches");

  const setTab = useCallback((next: Tab) => {
    setTabState(next);
    if (typeof window !== "undefined") {
      const u = new URL(window.location.href);
      if (next === "ready") u.searchParams.delete("tab");
      else u.searchParams.set("tab", next);
      if (next !== "automations") u.searchParams.delete("sub");
      window.history.replaceState(window.history.state, "", u);
    }
  }, []);

  const openWorkflows = useCallback(() => {
    setAutoSub("workflows");
    setTab("automations");
    if (typeof window !== "undefined") {
      const u = new URL(window.location.href);
      u.searchParams.set("tab", "automations");
      u.searchParams.set("sub", "workflows");
      window.history.replaceState(window.history.state, "", u);
    }
  }, [setTab]);

  const a = useAssist({
    onJobReady: (j) => {
      const rc = readyCount(j);
      tell({
        text: `Assist finished: ${jobTitle(j.text)} — ${rc > 0 ? "Ready for review" : "Completed"}`,
        action: { label: "Review", href: `/assist?job=${encodeURIComponent(j.job_id)}` },
      });
    },
  });

  const totalAssistItems = a.list.length + a.replies.length + a.todos.length + a.readySuggestions.length;
  const checkSwitches = !TOOLS.includes(tab as ToolTab) && !a.jobs.loading && !a.items.loading && totalAssistItems === 0 && !readOnly;
  const switchStatus = useRead<AutopilotArea>("/api/autopilot", (signal) => getAutopilot(signal), checkSwitches);
  const allSwitchesOff = useMemo(() => {
    const area = switchStatus.data;
    if (!area) return false;
    const drafts = area.my_drafts ?? [];
    const optIns = area.my_opt_ins ?? [];
    if (drafts.length === 0 && optIns.length === 0) return false;
    return drafts.every((c) => !c.on) && optIns.every((o) => !o.on);
  }, [switchStatus.data]);

  const [open, setOpen] = useState<Sel | null>(null);
  const [cursor, setCursor] = useState(0);
  const [ask, setAsk] = useState("");
  const [asking, setAsking] = useState(false);
  const [composing, setComposing] = useState(false);
  const field = useRef<HTMLInputElement>(null);
  const toolsRef = useRef<HTMLElement | null>(null);
  const queuesRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const resolved = resolveAssistTabParam(tabParam, showParam, subParam);
    if (tabParam || showParam) {
      setTabState(resolved.tab);
      if (resolved.readySub) setReadySub(resolved.readySub);
      if (resolved.historySub) setHistorySub(resolved.historySub);
      if (resolved.autoSub) setAutoSub(resolved.autoSub);
    }
    if (portParam === "1" && peekAssistPort()?.mode === "switch") {
      setTab("automations");
      setAutoSub("switches");
    }
    if (jobParam) {
      setOpen({ kind: "job", id: jobParam });
      if (!tabParam && !showParam) setTabState("ready");
    } else if (itemParam) {
      setOpen({ kind: "item", id: itemParam });
      if (!tabParam && !showParam) setTabState("ready");
    }
    if (newParam) {
      setComposing(true);
      setTimeout(() => field.current?.focus(), 30);
    }
  }, [jobParam, itemParam, newParam, showParam, tabParam, subParam, portParam, setTab]);

  // Unified, deduplicated queue rows for the 4 primary tabs.
  const readyDraftRows = useMemo<TRow[]>(
    () => [
      ...a.ready.map((j) => rowOf({ job: j }, "job")),
      ...a.readyItems.map((i) => rowOf({ item: i }, i.kind === "your_call" ? "your call" : "reply")),
    ],
    [a.ready, a.readyItems],
  );
  const readySuggestionRows = useMemo<TRow[]>(
    () => a.readySuggestions.map((s) => rowOf({ suggestion: s }, "suggestion")),
    [a.readySuggestions],
  );
  const readyAllRows = useMemo<TRow[]>(
    () => [...readyDraftRows, ...readySuggestionRows],
    [readyDraftRows, readySuggestionRows],
  );
  const inboxRows = useMemo<TRow[]>(
    () =>
      a.inboxItems.map((i) =>
        rowOf({ item: i }, i.kind === "todo" ? "task" : i.kind === "your_call" ? "your call" : "reply"),
      ),
    [a.inboxItems],
  );
  const workingRows = useMemo<TRow[]>(
    () => a.working.map((j) => rowOf({ job: j }, "running")),
    [a.working],
  );
  const historyRows = useMemo<TRow[]>(() => {
    const jobRows = a.finished.map((j) => rowOf({ job: j }, "finished"));
    const itemRows = a.historyItems.map((acted) => rowOf({ acted }, "history"));
    if (historySub === "completed") {
      return [...itemRows.filter((r) => r.historyStatus === "completed"), ...jobRows];
    }
    if (historySub === "snoozed") {
      return itemRows.filter((r) => r.historyStatus === "snoozed");
    }
    if (historySub === "dismissed") {
      return itemRows.filter((r) => r.historyStatus === "dismissed");
    }
    return [...itemRows, ...jobRows];
  }, [a.finished, a.historyItems, historySub]);

  const rows: TRow[] = useMemo(() => {
    if (TOOLS.includes(tab as ToolTab)) return [];
    if (tab === "ready") {
      if (readySub === "drafts") return readyDraftRows;
      if (readySub === "suggestions") return readySuggestionRows;
      return readyAllRows;
    }
    if (tab === "inbox") return inboxRows;
    if (tab === "working") return workingRows;
    if (tab === "history") return historySub === "activity" ? [] : historyRows;
    return readyAllRows;
  }, [tab, readySub, readyDraftRows, readySuggestionRows, readyAllRows, inboxRows, workingRows, historyRows, historySub]);

  const [order, setOrder] = useState<TRow[]>([]);
  const seq = order.length ? order : rows;

  // Keep a sensible selection on desktop split-pane so the right detail pane is never stranded.
  useEffect(() => {
    if (!isDesktop || TOOLS.includes(tab as ToolTab) || (tab === "history" && historySub === "activity")) return;
    if (seq.length === 0) {
      if (open && !(open.kind === "job" && a.job(open.id)) && !(open.kind === "item" && a.item(open.id))) {
        setOpen(null);
      }
      return;
    }
    const stillVisible = open && seq.some((r) => r.s.kind === open.kind && r.s.id === open.id);
    if (!stillVisible && !jobParam && !itemParam) {
      setOpen(seq[0].s);
      setCursor(0);
    }
  }, [isDesktop, tab, historySub, seq, open, jobParam, itemParam, a]);

  const [jobSystems, setJobSystems] = useState<string[]>([]);
  const [jobTone, setJobTone] = useState<"style" | "brief" | "executive" | "warm">("style");
  const [jobAutonomy, setJobAutonomy] = useState<"draft" | "whole">("whole");
  const toggleSystem = (sys: string) =>
    setJobSystems((prev) => (prev.includes(sys) ? prev.filter((x) => x !== sys) : [...prev, sys]));

  const start = async () => {
    if (!ask.trim()) return;
    const extras: string[] = [];
    if (jobSystems.length > 0) extras.push(`Systems scope: ${jobSystems.join(", ")}.`);
    if (jobTone === "brief") extras.push("Tone: brief and direct (2-3 lines).");
    else if (jobTone === "executive") extras.push("Tone: concise executive summary with clear actions.");
    else if (jobTone === "warm") extras.push("Tone: warm and consultative.");
    if (jobAutonomy === "whole") {
      extras.push("Prepare all required cross-system writes and drafts ready for approval, and read any linked web pages if relevant.");
    }
    const prompt = extras.length ? `${ask.trim()}\n\n[${extras.join(" ")}]` : ask.trim();
    setAsking(true);
    const r = await startJob(prompt);
    setAsking(false);
    tell({
      text: r.ok ? `Assist started: ${jobTitle(ask.trim())}` : r.message,
      ...(r.ok && r.id ? { action: { label: "View job", href: `/assist?job=${encodeURIComponent(r.id)}` } } : {}),
    });
    if (r.ok) {
      setAsk("");
      setJobSystems([]);
      setComposing(false);
      a.jobs.retry();
      setTab("working");
      if (r.id) setOpen({ kind: "job", id: r.id });
    }
  };

  const handleReopenRow = useCallback(
    async (r: TRow) => {
      if (!r.item) return;
      try {
        await reopenAutopilotItem(r.s.id, "reopen");
        a.restore(r.s.id);
        a.items.retry();
        tell({ text: `Reopened: ${r.title} — back in your active queue.` });
      } catch (e) {
        tell({ text: plainError(e) });
      }
    },
    [a, tell],
  );

  const loading = a.jobs.loading && a.items.loading && rows.length === 0;
  const syncingMore = !loading && (a.jobs.loading || a.items.loading);

  const PRIMARY_TABS: [PrimaryTab, string, number][] = [
    ["ready", "Ready for you", readyAllRows.length],
    ["inbox", "Inbox & Tasks", inboxRows.length],
    ["working", "Working", workingRows.length],
    ["history", "History", a.finished.length + a.historyItems.length],
  ];
  const TOOL_TABS: [ToolTab, string, typeof Workflow][] = [
    ["automations", "Automations", SlidersHorizontal],
    ["memory", "Memory", BookMarked],
  ];

  const isTool = TOOLS.includes(tab as ToolTab);
  const tool = isTool ? TOOL_TABS.find(([k]) => k === tab) : null;
  const idx = open ? seq.findIndex((r) => r.s.kind === open.kind && r.s.id === open.id) : -1;
  const move = (d: number) => {
    const k = Math.max(0, Math.min(seq.length - 1, (idx < 0 ? 0 : idx) + d));
    const n = seq[k];
    if (n) {
      setOpen(n.s);
      setCursor(k);
    }
  };

  const selectedKey = open ? `${open.kind}:${open.id}` : null;
  const hasSelectedEntity = Boolean(
    open &&
      ((open.kind === "job" && a.job(open.id)) ||
        (open.kind === "item" && a.item(open.id)) ||
        (open.kind === "suggestion" && a.suggestion(open.id))),
  );

  return (
    <div className={`wn mx-auto px-4 pt-2 pb-28 sm:px-6 xl:px-8 ${tab === "automations" ? "max-w-[1680px]" : "max-w-[1480px]"}`}>
      <PageBar title={tool ? `Assist, ${tool[1]}` : "Assist"} />
      <header className="assist-head">
        <div className="assist-row !flex-wrap gap-x-3 gap-y-2">
          <h1 className="assist-title shrink-0">
            {tool ? (
              <button type="button" onClick={() => setTab("ready")} className="text-[var(--w-ink-3)] transition-colors hover:text-[var(--w-ink)]">
                Assist
              </button>
            ) : (
              "Assist"
            )}
            {tool && (
              <>
                <span className="mx-2 text-muted">/</span>
                {tool[1]}
              </>
            )}
          </h1>
          <div className="ml-auto flex max-w-full min-w-0 flex-wrap items-center gap-2 sm:flex-nowrap">
            <Glass className="max-w-full rounded-full">
              <nav
                ref={toolsRef}
                data-lg-glide-host=""
                aria-label="How Assist works for you"
                className="tools assist-tools relative max-w-full overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
              >
                <LiquidGlidePill
                  containerRef={toolsRef}
                  itemSelector="button"
                  activeSelector='button[aria-current="page"]'
                  axis="horizontal"
                  variant="toolbar"
                  activeKey={tab}
                />
                {TOOL_TABS.map(([k, l, I]) => (
                  <button
                    key={k}
                    type="button"
                    className="shrink-0 whitespace-nowrap"
                    aria-current={tab === k ? "page" : undefined}
                    {...hoverPrefetchProps(tab === k ? null : `assist-tab:${k}`, () => warmAssistToolTab(k))}
                    onClick={() => setTab(k)}
                  >
                    <I className="size-4 shrink-0" strokeWidth={2} />
                    {l}
                  </button>
                ))}
              </nav>
            </Glass>
            <button
              type="button"
              className="btn btn-primary btn-sm shrink-0 whitespace-nowrap"
              disabled={readOnly}
              title={readOnlyTip}
              aria-expanded={composing}
              onClick={() => {
                if (readOnly) return;
                if (tool) setTab("ready");
                setComposing((c) => !c || !!tool);
                setTimeout(() => field.current?.focus(), 30);
              }}
            >
              <Workflow className="size-4 shrink-0" />
              New job
            </button>
          </div>
        </div>

        {!tool && (
          <div
            ref={queuesRef}
            data-lg-glide-host=""
            role="tablist"
            aria-label="Work"
            className="queues relative overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
          >
            <LiquidGlidePill
              containerRef={queuesRef}
              itemSelector='button[role="tab"]'
              activeSelector='button[aria-selected="true"]'
              axis="horizontal"
              variant="tabs"
              activeKey={`${tab}|${loading ? "1" : "0"}`}
            />
            {PRIMARY_TABS.map(([k, l, n]) => (
              <button
                key={k}
                role="tab"
                className="shrink-0 whitespace-nowrap"
                aria-selected={tab === k}
                {...hoverPrefetchProps(tab === k ? null : `assist-tab:${k}`, () => warmAssistToolTab(k))}
                onClick={() => {
                  setTab(k);
                  setCursor(0);
                }}
              >
                {l}
                {!loading ? <span className="n">{n}</span> : null}
              </button>
            ))}
          </div>
        )}
      </header>

      {!tool && composing && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void start();
          }}
          className="card composer mt-3 space-y-2.5 p-3"
          data-testid="assist-new-job-form"
        >
          <div className="flex items-center gap-3 pl-1">
            <label htmlFor="wjob" className="sr-only">
              Give Assist a job
            </label>
            <input
              ref={field}
              id="wjob"
              name="job"
              autoComplete="off"
              value={ask}
              onChange={(e) => setAsk(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Escape") setComposing(false);
              }}
              placeholder="For example: chase POs more than two weeks late, update Mission Control tasks, and draft supplier emails"
              className="h-9 flex-1 bg-transparent text-[15px] outline-none placeholder:text-[var(--w-ink-3)]"
            />
            <button type="submit" disabled={!ask.trim() || asking} className="btn btn-primary btn-sm shrink-0 whitespace-nowrap">
              {asking ? <Loader2 className="size-4 animate-spin" /> : <ArrowUp className="size-4" />}
              Start job
            </button>
          </div>
          <div className="flex flex-wrap items-center gap-x-4 gap-y-2 border-t border-[var(--w-line)] pt-2 text-[12px]">
            <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Target systems">
              <span className="mr-1 font-medium text-[var(--w-ink-3)]">Systems:</span>
              {(["Mail", "Teams", "Calendar", "Planner", "Mission Control", "Portal", "BC", "SharePoint", "Web links"] as const).map((sys) => {
                const on = jobSystems.includes(sys);
                return (
                  <button
                    key={sys}
                    type="button"
                    aria-pressed={on}
                    onClick={() => toggleSystem(sys)}
                    className={`rounded-md border px-2 py-0.5 transition-colors cursor-pointer ${
                      on ? "border-[var(--w-accent)] bg-[var(--w-accent)]/12 font-semibold text-[var(--w-ink)]" : "border-[var(--w-line)] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                    }`}
                  >
                    {sys}
                  </button>
                );
              })}
              {jobSystems.length === 0 && <span className="ml-1 text-[11.5px] text-[var(--w-ink-3)]">All systems</span>}
            </div>
            <div className="flex flex-wrap items-center gap-1" role="group" aria-label="Voice and tone">
              <span className="mr-1 font-medium text-[var(--w-ink-3)]">Voice:</span>
              {([
                ["style", "My style"],
                ["brief", "Brief"],
                ["executive", "Executive"],
                ["warm", "Warm"],
              ] as const).map(([k, lbl]) => (
                <button
                  key={k}
                  type="button"
                  aria-pressed={jobTone === k}
                  onClick={() => setJobTone(k)}
                  className={`rounded-md border px-2 py-0.5 transition-colors cursor-pointer ${
                    jobTone === k ? "border-[var(--w-accent)] bg-[var(--w-accent)]/12 font-semibold text-[var(--w-ink)]" : "border-[var(--w-line)] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                  }`}
                >
                  {lbl}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-1" role="group" aria-label="Job mode">
              {([
                ["whole", "Whole job (all writes)", "Prepares drafts and system updates; every write waits for your confirmation."],
                ["draft", "Draft only", "Prepares drafts only, without proposing system writes."],
              ] as const).map(([k, lbl, tip]) => (
                <button
                  key={k}
                  type="button"
                  title={tip}
                  aria-pressed={jobAutonomy === k}
                  onClick={() => setJobAutonomy(k)}
                  className={`rounded-md border px-2 py-0.5 transition-colors cursor-pointer ${
                    jobAutonomy === k ? "border-[var(--w-accent)] bg-[var(--w-accent)]/12 font-semibold text-[var(--w-ink)]" : "border-[var(--w-line)] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                  }`}
                >
                  {lbl}
                </button>
              ))}
            </div>
          </div>
        </form>
      )}

      {tab === "automations" ? (
        <div className="mt-5 space-y-4" data-testid="assist-automations-view">
          <div className="flex flex-wrap items-center justify-between gap-3">
            <SlideSeg
              label="Automation type"
              value={autoSub}
              onChange={setAutoSub}
              options={[
                ["switches", "Built-in switches"],
                ["workflows", "Custom workflows"],
              ] as const}
            />
            <SidebarPinButton
              id={`assist:automations:${autoSub}`}
              label={autoSub === "workflows" ? "Assist · Custom workflows" : "Assist · Automations"}
              href={autoSub === "workflows" ? "/assist?tab=workflows" : "/assist?tab=automations"}
              kind="workflow"
              compact
              testId="pin-assist-automations"
            />
          </div>
          <SafeBoundary label="Automations" resetKey={autoSub}>
            {autoSub === "switches" ? <SwitchesTab /> : <WorkflowStudio />}
          </SafeBoundary>
        </div>
      ) : tab === "memory" ? (
        <div className="mt-6" data-testid="assist-memory-tab">
          <SafeBoundary label="Memory">
            <AssistMemoryView />
          </SafeBoundary>
        </div>
      ) : (
        <div className="mt-3">
          {tab === "ready" && readySuggestionRows.length > 0 && (
            <div className="mb-2.5 flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter ready work" data-testid="ready-sub-filters">
              {([
                ["all", `All ready (${readyAllRows.length})`],
                ["drafts", `Assist drafts (${readyDraftRows.length})`],
                ["suggestions", `Proactive suggestions (${readySuggestionRows.length})`],
              ] as const).map(([k, lbl]) => (
                <button
                  key={k}
                  type="button"
                  aria-pressed={readySub === k}
                  onClick={() => {
                    setReadySub(k);
                    setCursor(0);
                  }}
                  className={`h-7 rounded-md px-2.5 text-[12.5px] font-medium transition-colors cursor-pointer ${
                    readySub === k ? "bg-surface-2 text-fg ring-1 ring-border-strong" : "text-muted hover:bg-hover hover:text-fg"
                  }`}
                >
                  {lbl}
                </button>
              ))}
            </div>
          )}

          {tab === "history" && (
            <div className="mb-3 flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter history" data-testid="history-sub-filters">
              {([
                ["all", `All (${a.finished.length + a.historyItems.length})`],
                ["completed", `Completed (${a.finished.length + a.historyItems.filter((h) => h.status === "completed").length})`],
                ["snoozed", `Snoozed (${a.historyItems.filter((h) => h.status === "snoozed").length})`],
                ["dismissed", `Dismissed (${a.historyItems.filter((h) => h.status === "dismissed").length})`],
                ["activity", "Activity log"],
              ] as const).map(([k, lbl]) => (
                <button
                  key={k}
                  type="button"
                  aria-pressed={historySub === k}
                  onClick={() => {
                    setHistorySub(k);
                    setCursor(0);
                  }}
                  className={`h-7 rounded-md px-2.5 text-[12.5px] font-medium transition-colors cursor-pointer ${
                    historySub === k ? "bg-surface-2 text-fg ring-1 ring-border-strong" : "text-muted hover:bg-hover hover:text-fg"
                  }`}
                >
                  {lbl}
                </button>
              ))}
            </div>
          )}

          {tab === "history" && historySub === "activity" ? (
            <div className="card mt-6 min-w-0 overflow-hidden p-5">
              <LogTab />
            </div>
          ) : (
            <>
              {syncingMore && (
                <p className="mb-2 inline-flex items-center gap-1.5 text-[12.5px] text-[var(--w-ink-3)]">
                  <Loader2 className="size-3.5 animate-spin" />
                  Checking inbox drafts
                </p>
              )}
              {loading && (
                <div className="space-y-2">
                  {[0, 1, 2, 3, 4].map((i) => (
                    <div key={i} className="h-[56px] rounded-[12px] bg-[var(--w-well)]" />
                  ))}
                </div>
              )}
              {!loading &&
                (() => {
                  const isItemTab = tab === "inbox";
                  const isJobTab = tab === "working";
                  const blockingItemError = isItemTab && Boolean(a.items.error) && rows.length === 0;
                  const blockingJobError = isJobTab && Boolean(a.jobs.error) && rows.length === 0;
                  const blockingReadyError = tab === "ready" && Boolean(a.jobs.error) && Boolean(a.items.error) && rows.length === 0;

                  if (blockingItemError) {
                    return <LoadProblem className="mt-4" message="Messages and tasks could not be read right now." onRetry={a.items.retry} />;
                  }
                  if (blockingJobError) {
                    return <LoadProblem className="mt-4" message="Jobs could not be read right now." onRetry={a.jobs.retry} />;
                  }
                  if (blockingReadyError) {
                    return (
                      <LoadProblem
                        className="mt-4"
                        message="Jobs and messages could not be read right now."
                        onRetry={() => {
                          a.jobs.retry();
                          a.items.retry();
                        }}
                      />
                    );
                  }

                  const emptyText =
                    ({
                      ready: "Nothing is ready to approve. Give Assist a job and its prepared drafts land here.",
                      inbox: "No open messages or tasks need triage right now.",
                      working: "Nothing is running right now.",
                      history:
                        historySub === "snoozed"
                          ? "No snoozed items."
                          : historySub === "dismissed"
                            ? "No dismissed items."
                            : "No completed items or finished jobs yet.",
                    } as Record<string, string>)[tab] ?? "";

                  const showSplitPane = isDesktop && (rows.length > 0 || hasSelectedEntity);

                  return (
                    <>
                      {a.jobs.error && (tab === "ready" || isJobTab) && (
                        <LoadProblem className="mb-3" message="Jobs could not be read right now." onRetry={a.jobs.retry} />
                      )}
                      {a.items.error && (tab === "ready" || isItemTab) && (
                        <LoadProblem className="mb-3" message="Messages could not be read right now." onRetry={a.items.retry} />
                      )}
                      {rows.length === 0 && allSwitchesOff && (tab === "ready" || tab === "inbox") && (
                        <div className="card mb-4 flex flex-wrap items-center justify-between gap-4 px-5 py-4" data-testid="assist-switches-onboarding">
                          <div className="min-w-0 flex-1 space-y-1">
                            <p className="text-[15px] font-semibold text-[var(--w-ink)]">All your Assist switches are off</p>
                            <p className="text-[14px] text-[var(--w-ink-2)]">
                              Turn on switches like Supplier follow-ups or Collections to let Assist prepare work for you. Every draft still waits for your approval before anything goes out.
                            </p>
                          </div>
                          <button
                            type="button"
                            className="btn btn-primary btn-sm shrink-0"
                            onClick={() => {
                              setAutoSub("switches");
                              setTab("automations");
                            }}
                          >
                            <SlidersHorizontal className="size-4" aria-hidden />
                            Open Automations
                          </button>
                        </div>
                      )}

                      {showSplitPane ? (
                        <div
                          className="grid grid-cols-1 gap-5 lg:grid-cols-[minmax(320px,380px)_minmax(0,1fr)] lg:items-start"
                          data-testid="assist-split-pane"
                        >
                          <div className="min-w-0 lg:sticky lg:top-4 lg:max-h-[calc(100vh-140px)] lg:overflow-y-auto lg:pr-1">
                            <Triage
                              key={`${tab}:${readySub}:${historySub}`}
                              rows={rows}
                              a={a}
                              compact
                              selectedKey={selectedKey}
                              cursor={cursor}
                              setCursor={setCursor}
                              onOrder={setOrder}
                              onOpen={(r) => setOpen(r.s)}
                              onReopen={tab === "history" ? handleReopenRow : undefined}
                              empty={emptyText}
                            />
                          </div>
                          <div className="min-w-0" data-testid="assist-detail-pane">
                            {hasSelectedEntity && open ? (
                              <div className="card overflow-hidden">
                                <DetailContent
                                  a={a}
                                  open={open}
                                  idx={idx}
                                  count={seq.length}
                                  move={move}
                                  onReopenItem={handleReopenRow}
                                  isHistory={tab === "history"}
                                  readOnly={readOnly}
                                  readOnlyTip={readOnlyTip}
                                  onOpenWorkflows={openWorkflows}
                                />
                              </div>
                            ) : (
                              <div className="card flex min-h-[260px] flex-col items-center justify-center p-8 text-center">
                                <Workflow className="mb-2 size-6 text-[var(--w-ink-3)]" aria-hidden />
                                <p className="text-[15px] font-semibold text-[var(--w-ink)]">Select an item to review</p>
                                <p className="mt-1 text-[13.5px] text-[var(--w-ink-2)]">
                                  Choose any draft, message, or task on the left to inspect and edit inline.
                                </p>
                              </div>
                            )}
                          </div>
                        </div>
                      ) : (
                        <Triage
                          key={`${tab}:${readySub}:${historySub}`}
                          rows={rows}
                          a={a}
                          selectedKey={selectedKey}
                          cursor={cursor}
                          setCursor={setCursor}
                          onOrder={setOrder}
                          onOpen={(r) => setOpen(r.s)}
                          onReopen={tab === "history" ? handleReopenRow : undefined}
                          empty={emptyText}
                        />
                      )}
                    </>
                  );
                })()}
            </>
          )}
        </div>
      )}

      {/* Slide-over detail sheet ONLY on mobile (<1024px) */}
      {!isDesktop && (
        <MobileInspectorSheet
          a={a}
          open={open}
          onClose={() => setOpen(null)}
          idx={idx}
          count={seq.length}
          move={move}
          onReopenItem={handleReopenRow}
          isHistory={tab === "history"}
          readOnly={readOnly}
          readOnlyTip={readOnlyTip}
          onOpenWorkflows={openWorkflows}
        />
      )}
    </div>
  );
}

export default function WAssist() {
  return (
    <Suspense fallback={null}>
      <WAssistInner />
    </Suspense>
  );
}

/* ---------- Controlled Checklist State persisted per job ---------- */
const CHECKLIST_STORAGE_PREFIX = "workbench.assist.checklist.v1:";

function readChecklistState(jobId: string): Record<number, boolean> {
  if (typeof window === "undefined") return {};
  try {
    const raw = window.sessionStorage.getItem(`${CHECKLIST_STORAGE_PREFIX}${jobId}`);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === "object" ? (parsed as Record<number, boolean>) : {};
  } catch {
    return {};
  }
}

function writeChecklistState(jobId: string, state: Record<number, boolean>): void {
  if (typeof window === "undefined") return;
  try {
    window.sessionStorage.setItem(`${CHECKLIST_STORAGE_PREFIX}${jobId}`, JSON.stringify(state));
  } catch {
    // ignore private window
  }
}

function JobChecklist({ job }: { job: AssistJob }) {
  const [checked, setChecked] = useState<Record<number, boolean>>(() => readChecklistState(job.job_id));
  useEffect(() => {
    setChecked(readChecklistState(job.job_id));
  }, [job.job_id]);

  const toggle = (i: number) => {
    setChecked((prev) => {
      const next = { ...prev, [i]: !prev[i] };
      writeChecklistState(job.job_id, next);
      return next;
    });
  };

  const checkedCount = job.checklist.filter((_, i) => Boolean(checked[i])).length;

  return (
    <section className="well px-5 py-4" data-testid="assist-job-checklist">
      <div className="flex items-center justify-between gap-2">
        <h2 className="t-sec">Check before you approve</h2>
        <span className="t-meta num" data-testid="checklist-progress">
          {checkedCount} of {job.checklist.length} checked
        </span>
      </div>
      <ul className="mt-3 space-y-2.5">
        {job.checklist.map((c, i) => (
          <li key={i} className="grid grid-cols-[22px_1fr] gap-3 text-[15px] leading-[23px]">
            <input
              type="checkbox"
              className="check"
              checked={Boolean(checked[i])}
              onChange={() => toggle(i)}
              aria-label={`Checked: ${c.text.slice(0, 60)}`}
            />
            <span className={checked[i] ? "line-through opacity-60" : ""}>
              <Rich text={c.text} className="!text-[15px] !leading-[23px]" />
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

/* ---------- Inline Suggestion Detail Card inside unified Ready for you split-pane ---------- */
function resolveSugRecipient(to: SuggestionDraft["to"] | string | string[] | null | undefined): {
  display: string;
  email: string;
} {
  if (!to) return { display: "", email: "" };
  if (typeof to === "string") return { display: to.trim(), email: to.includes("@") ? to.trim() : "" };
  if (Array.isArray(to)) {
    const clean = to.map((x) => String(x ?? "").trim()).filter(Boolean);
    return { display: clean.join(", "), email: clean.filter((x) => x.includes("@")).join(", ") };
  }
  const addr = to.address?.trim() ?? "";
  return { display: to.name && addr ? `${to.name} <${addr}>` : addr || to.name?.trim() || "", email: addr };
}

function workflowPromptFor(s: ProactiveSuggestion): string {
  const head = suggestionHeadline(s).replace(/\s{2,}/g, " ").trim();
  const act = (s.action?.text ?? "").trim();
  if (act) return `Every Monday at 8:00 AM, check for items like "${head}" and prepare: ${act}`;
  return `Every Monday at 8:00 AM, monitor for items like "${head}" and draft the follow-up.`;
}

function SuggestionDetailCard({
  s,
  a,
  onAfterAction,
  readOnly,
  readOnlyTip,
  onOpenWorkflows,
}: {
  s: ProactiveSuggestion;
  a: ReturnType<typeof useAssist>;
  onAfterAction: () => void;
  readOnly?: boolean;
  readOnlyTip?: string;
  onOpenWorkflows?: () => void;
}) {
  const { tell } = useW();
  const recipient = resolveSugRecipient(s.draft?.to as SuggestionDraft["to"] | string | string[] | null | undefined);
  const [draftTo, setDraftTo] = useState(recipient.email);
  const [draftSubject, setDraftSubject] = useState(s.draft?.subject ?? "");
  const [draftBody, setDraftBody] = useState(s.draft?.body ?? "");
  const [copied, setCopied] = useState(false);
  const [creatingWf, setCreatingWf] = useState(false);
  const [createdWfIds, setCreatedWfIds] = useState<Record<string, string>>({});
  const [workflowError, setWorkflowError] = useState<string | null>(null);
  const [activeOffer, setActiveOffer] = useState<CardActionOffer | null>(null);

  useEffect(() => {
    setDraftTo(recipient.email);
    setDraftSubject(s.draft?.subject ?? "");
    setDraftBody(s.draft?.body ?? "");
    setWorkflowError(null);
    setActiveOffer(null);
  }, [s.id, recipient.email, s.draft?.subject, s.draft?.body]);

  const headline = suggestionHeadline(s).replace(/\s{2,}/g, " ").trim();
  const href =
    safeHref(s.subject?.open_url) ??
    (s.subject?.type && s.subject?.object_id ? objectHref(s.subject.type, s.subject.object_id) : "/records");
  const isInternal = s.draft?.audience === "internal";
  const offers = s.actions ?? [];
  const sendOffer = offers.find((o) => o.kind === "send_email" || o.kind === "reply_in_thread") ?? null;
  const dismissOffer = offers.find((o) => o.kind === "dismiss") ?? null;
  const workflowId = createdWfIds[s.id];
  const preset: Preset | undefined = useMemo(() => {
    const addrs = splitAddresses(draftTo);
    return addrs.length > 0 ? { to: addrs } : undefined;
  }, [draftTo]);

  const copyLive = () => {
    const text = [draftTo ? `To: ${draftTo}` : "", draftSubject ? `Subject: ${draftSubject}` : "", draftBody].filter(Boolean).join("\n\n");
    void navigator.clipboard?.writeText(text);
    setCopied(true);
    tell({ text: `Copied draft: ${headline}` });
    setTimeout(() => setCopied(false), 1500);
  };

  const turnIntoWorkflow = async () => {
    if (creatingWf || readOnly || Boolean(viewingAs())) return;
    setCreatingWf(true);
    setWorkflowError(null);
    try {
      const wf = await createAssistWorkflow({
        plain_text: workflowPromptFor(s),
        name: headline.slice(0, 80),
      });
      setCreatedWfIds((prev) => ({ ...prev, [s.id]: wf?.workflow_id || "created" }));
      tell({
        text: `Workflow created for "${headline}"`,
        action: { label: "Open workflows", href: "/assist?tab=automations&sub=workflows" },
      });
    } catch (e) {
      const msg = plainError(e);
      setWorkflowError(msg);
      tell({ text: msg });
    } finally {
      setCreatingWf(false);
    }
  };

  return (
    <div className="space-y-5" data-testid="assist-suggestion-detail">
      {s.action?.text && (
        <section className="well px-5 py-3.5">
          <p className="t-meta">Suggested action</p>
          <p className="mt-1 text-[15px] text-[var(--w-ink)]">{s.action.text}</p>
        </section>
      )}
      <article className="card overflow-clip">
        <header className="flex items-center gap-3 px-5 pt-4 pb-3">
          <span className="glyph g-teal">
            <Mail />
          </span>
          <div className="min-w-0 flex-1">
            <h3 className="t-sec">
              {s.draft ? (isInternal ? "Internal draft" : "Email draft") : "Follow-up details"}
            </h3>
            <p className="t-meta">
              {s.draft ? "Edit inline below before sending" : "Open the record or save as a recurring workflow"}
            </p>
          </div>
          <Link href={href} className="btn btn-sm inline-flex items-center gap-1">
            Open record
            <ArrowUpRight className="size-3.5" aria-hidden />
          </Link>
        </header>
        {s.draft ? (
          <>
            <dl className="mx-5 grid grid-cols-[72px_1fr] items-center gap-x-3 gap-y-2 border-t border-[var(--w-line)] py-3 text-[14.5px]">
              <dt className="text-[var(--w-ink-3)]">To</dt>
              <dd>
                {isInternal ? (
                  <span>{recipient.display || "Internal team"}</span>
                ) : (
                  <input
                    type="email"
                    value={draftTo}
                    onChange={(e) => setDraftTo(e.target.value)}
                    placeholder="Add recipient email"
                    aria-label="To"
                    className="h-8 w-full rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[14px] text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                  />
                )}
              </dd>
              <dt className="text-[var(--w-ink-3)]">Subject</dt>
              <dd>
                <input
                  type="text"
                  value={draftSubject}
                  onChange={(e) => setDraftSubject(e.target.value)}
                  aria-label="Subject"
                  className="h-8 w-full rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-2.5 text-[14px] font-semibold text-[var(--w-ink)] outline-none focus:border-[var(--w-accent)]"
                />
              </dd>
            </dl>
            <div className="mx-5 border-t border-[var(--w-line)] py-4">
              <label htmlFor={`sug-body-${s.id}`} className="sr-only">
                Draft message
              </label>
              <textarea
                id={`sug-body-${s.id}`}
                value={draftBody}
                onChange={(e) => setDraftBody(e.target.value)}
                rows={7}
                className="t-read block w-full resize-y rounded-[10px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] p-3 outline-none focus:border-[var(--w-accent)]"
              />
            </div>
          </>
        ) : (
          <div className="mx-5 border-t border-[var(--w-line)] py-4 text-[14.5px] leading-[1.6] text-[var(--w-ink-2)]">
            No outgoing draft is prepared for this item yet. Open the record to inspect details or turn it into a recurring workflow.
          </div>
        )}
        {workflowError && (
          <div
            role="alert"
            data-testid="suggestion-workflow-error"
            className="mx-5 mb-3 rounded-[10px] bg-[var(--w-red-tint)] px-3.5 py-2.5 text-[13.5px] text-[var(--w-red)]"
          >
            {workflowError}
          </div>
        )}
        <footer className="sticky bottom-0 z-10 flex flex-wrap items-center gap-2 border-t border-[var(--w-line)] bg-[var(--w-canvas)]/95 px-5 py-3 backdrop-blur-sm">
          {s.draft && sendOffer && (
            <button
              type="button"
              className="btn btn-primary"
              disabled={readOnly}
              title={readOnlyTip}
              onClick={() => {
                if (!readOnly) setActiveOffer(sendOffer);
              }}
            >
              <Send className="size-4" />
              {isInternal ? "Review & prepare" : "Approve and send"}
            </button>
          )}
          {s.draft && (
            <button type="button" className="btn btn-quiet" onClick={copyLive}>
              {copied ? <Check className="size-4" /> : <Copy className="size-4" />}
              {copied ? "Copied" : "Copy text"}
            </button>
          )}
          {workflowId ? (
            <span
              className="inline-flex items-center gap-1.5 rounded-[var(--r-control)] bg-[var(--w-green-tint)] px-3 py-1.5 text-[13.5px] font-medium text-[var(--w-green)]"
              data-testid="suggestion-workflow-created"
            >
              <CheckCircle2 className="size-4 shrink-0" aria-hidden />
              <span>Added as workflow</span>
              <Link
                href="/assist?tab=automations&sub=workflows"
                onClick={onOpenWorkflows}
                className="ml-1 font-semibold text-[var(--w-accent)] underline underline-offset-2"
              >
                Open workflows
              </Link>
            </span>
          ) : (
            <button
              type="button"
              className="btn"
              disabled={creatingWf || readOnly}
              title={readOnlyTip}
              data-testid="suggestion-turn-into-workflow"
              onClick={() => void turnIntoWorkflow()}
            >
              <Repeat className="size-4" />
              {creatingWf ? "Saving..." : "Turn into workflow"}
            </button>
          )}
          <button
            type="button"
            className="btn btn-quiet ml-auto"
            disabled={readOnly}
            title={readOnlyTip}
            onClick={() => {
              if (readOnly) return;
              if (dismissOffer) {
                setActiveOffer(dismissOffer);
              } else {
                a.dismissSuggestion(s.id);
                tell({
                  text: `Dismissed: ${headline}`,
                  undo: () => a.restoreSuggestion(s.id),
                });
                onAfterAction();
              }
            }}
          >
            <Trash2 className="size-4" />
            Not needed
          </button>
        </footer>
      </article>

      {activeOffer && (
        <ActionDialog
          card={s}
          offer={activeOffer}
          state={a.actionStates[s.id]}
          preset={activeOffer.kind === "send_email" ? preset : undefined}
          onClose={() => setActiveOffer(null)}
          onDone={(r) => {
            setActiveOffer(null);
            a.markSuggestionState(r);
            tell({ text: `Updated: ${headline}` });
            onAfterAction();
          }}
        />
      )}
    </div>
  );
}

/* ---------- Shared Detail Content (used inline on desktop split-pane & inside Dialog on mobile) ---------- */
function DetailContent({
  a,
  open,
  idx,
  count,
  move,
  onClose,
  onReopenItem,
  isHistory,
  readOnly,
  readOnlyTip,
  onOpenWorkflows,
}: {
  a: ReturnType<typeof useAssist>;
  open: Sel;
  idx: number;
  count: number;
  move: (d: number) => void;
  onClose?: () => void;
  onReopenItem?: (r: TRow) => Promise<void> | void;
  isHistory?: boolean;
  readOnly?: boolean;
  readOnlyTip?: string;
  onOpenWorkflows?: () => void;
}) {
  const { tell } = useW();
  const [viewState, setViewState] = useState<{ id: string | null; view: "work" | "trail" }>({ id: null, view: "work" });
  const openId = open.id;
  const view: "work" | "trail" = viewState.id === openId ? viewState.view : "work";
  const setView = (next: "work" | "trail") => setViewState({ id: openId, view: next });
  const bodyRef = useRef<HTMLDivElement>(null);
  const [bodyScrolled, setBodyScrolled] = useState(false);

  useEffect(() => {
    if (bodyRef.current) bodyRef.current.scrollTop = 0;
    setBodyScrolled(false);
  }, [openId, view]);

  const job = open.kind === "job" ? a.job(open.id) : null;
  const item = open.kind === "item" ? a.item(open.id) : null;
  const suggestion = open.kind === "suggestion" ? a.suggestion(open.id) : null;
  const actedEntry = item ? a.historyItems.find((h) => h.item.item_id === item.item_id) ?? null : null;
  const steps = a.steps[open.id];
  const trail = job ? jobTrail(job, steps) : item ? itemTrail(item, steps) : [];
  const recordCount = job ? job.pieces.reduce((n, p) => n + p.planned_records.length, 0) : (item?.links?.length ?? 0);

  if (!job && !item && !suggestion) return null;

  const heading = job
    ? jobTitle(job.text)
    : suggestion
      ? suggestionHeadline(suggestion).replace(/\s{2,}/g, " ").trim()
      : item
        ? item.message && !item.subject && item.message.trim().startsWith(itemTitle(item).replace(/…$/, ""))
          ? `${item.channel === "teams" ? "Teams message" : "Email"} from ${formatPersonName(item.sender) || "sender"}`
          : itemTitle(item)
        : "Item";

  const handleItemGone = (id: string, what: string, meta?: ItemDecisionMeta) => {
    if (!item) return;
    const status: ActedStatus =
      meta?.decision === "snooze" ? "snoozed" : meta?.decision === "reject" ? "dismissed" : "completed";
    a.recordAction(item, status, what, meta?.until);
    const title = itemTitle(item);
    tell({
      text:
        status === "snoozed"
          ? `Moved to tomorrow (8:00 AM): ${title} — in History`
          : `${what}: ${title} — in History`,
      undo: async () => {
        await reopenAutopilotItem(id, "undo");
        a.restore(id);
        a.items.retry();
      },
    });
    move(1);
  };

  return (
    <div
      className="flex flex-col"
      onKeyDown={(e) => {
        if ((e.target as HTMLElement).closest("input,textarea,select")) return;
        if (e.key === "j") {
          e.preventDefault();
          move(1);
        }
        if (e.key === "k") {
          e.preventDefault();
          move(-1);
        }
      }}
    >
      <div className="flex items-center justify-between gap-3 px-6 pt-5">
        <span className="t-meta num">{idx >= 0 ? `${idx + 1} of ${count}` : ""}</span>
        <div className="flex items-center gap-1.5">
          {(job || item) && (
            <Link
              href="/ask?port=1"
              data-testid="assist-open-in-ask"
              onClick={() => {
                if (job) {
                  const piecesSummary = job.pieces
                    .slice(0, 4)
                    .map((p) => `- **${p.title}**: ${p.summary || p.reply || p.status}`)
                    .join("\n");
                  portToAsk(
                    assistItemPortPayload(
                      {
                        id: job.job_id,
                        title: jobTitle(job.text),
                        kind: "Assist job",
                        status: job.status,
                        when: job.requested_at ? at(job.requested_at) : undefined,
                        summary: [job.summary || job.message, piecesSummary].filter(Boolean).join("\n\n"),
                      },
                      { isJob: true, backHref: `/assist?job=${encodeURIComponent(job.job_id)}` },
                    ),
                  );
                } else if (item) {
                  const factLines = (item.facts ?? []).slice(0, 8).map((f) => `- ${f}`).join("\n");
                  portToAsk(
                    assistItemPortPayload(
                      {
                        id: item.item_id,
                        title: item.subject || itemTitle(item) || item.sender || "Assist item",
                        kind: item.category_label || item.kind,
                        status: item.state || undefined,
                        when: at(item.created_at),
                        who: item.sender || undefined,
                        summary: [item.summary || item.message, factLines].filter(Boolean).join("\n\n"),
                        draft: item.body || undefined,
                      },
                      { isJob: false, backHref: "/assist" },
                    ),
                  );
                }
              }}
              className="btn btn-sm inline-flex items-center gap-1"
              title="Open this item in Ask with full context"
            >
              <span>Open in Ask</span>
              <ArrowUpRight className="size-3.5" aria-hidden />
            </Link>
          )}
          <button type="button" aria-label="Previous (K)" title="Previous (K)" onClick={() => move(-1)} disabled={idx <= 0} className="btn btn-sm !px-2">
            <ChevronUp className="size-4" />
          </button>
          <button type="button" aria-label="Next (J)" title="Next (J)" onClick={() => move(1)} disabled={idx < 0 || idx >= count - 1} className="btn btn-sm !px-2">
            <ChevronDown className="size-4" />
          </button>
          {onClose && (
            <button type="button" aria-label="Close" onClick={onClose} className="btn btn-quiet btn-sm !px-2">
              <X className="size-5" />
            </button>
          )}
        </div>
      </div>

      <div className="px-6 pt-3">
        {item && (
          <p className="flex items-center gap-2.5 text-[15px]">
            <Who name={item.sender} channel={item.channel === "teams" ? "teams" : item.channel === "system" ? "system" : "mail"} />
            <span className="font-semibold">{formatPersonName(item.sender) || "A system"}</span>
            <span className="t-meta">
              {item.channel === "teams" ? "Teams" : item.channel === "system" ? "System" : "Email"}, {at(item.created_at)}
            </span>
          </p>
        )}
        {suggestion && (
          <p className="flex items-center gap-2 text-[13.5px] font-medium text-[var(--w-ink-2)]">
            <Lightbulb className="size-4 text-[var(--w-accent)]" aria-hidden />
            Proactive follow-up suggestion
          </p>
        )}
        <h2 className="mt-2 text-[22px] leading-[28px] font-bold tracking-[-0.02em]" data-testid="assist-detail-title">
          {heading}
        </h2>
        {job && (
          <dl
            className="mt-4 grid grid-cols-2 gap-px overflow-hidden rounded-[var(--r-card)] bg-[var(--w-line)] shadow-[var(--w-shadow-1)] sm:grid-cols-4"
            data-testid="assist-job-meta"
          >
            {[
              ["Asked", at(job.requested_at)],
              ["Status", jobStatusLabel(job)],
              [
                "Ready for you",
                readyCount(job) > 0
                  ? `${readyCount(job)} of ${job.pieces.length}`
                  : `${job.pieces.length} decided`,
              ],
              ["Records read", String(recordCount)],
            ].map(([k, v]) => (
              <div key={k} className="bg-[var(--w-canvas)] px-3.5 py-2.5">
                <dt className="t-meta">{k}</dt>
                <dd className="num mt-0.5 text-[14.5px] font-semibold">{v}</dd>
              </div>
            ))}
          </dl>
        )}
        {!suggestion && (
          <div className="mt-4 pb-3">
            <SlideSeg
              label="Show"
              value={view}
              onChange={setView}
              options={[
                ["work", job ? "The work" : "Message"],
                [
                  "trail",
                  `Chain of custody, ${trail.length} ${trail.length === 1 ? "step" : "steps"}${
                    recordCount ? `, ${recordCount} ${recordCount === 1 ? "record" : "records"}` : ""
                  }`,
                ],
              ] as const}
            />
          </div>
        )}
      </div>

      <div
        ref={bodyRef}
        onScroll={(e) => setBodyScrolled(e.currentTarget.scrollTop > 4)}
        className={`min-h-0 flex-1 overflow-y-auto border-t px-6 pt-4 pb-6 transition-colors ${bodyScrolled ? "border-border-strong" : "border-border"}`}
      >
        <SafeBoundary label="Inspector" resetKey={open.id}>
          {suggestion ? (
            <SuggestionDetailCard
              s={suggestion}
              a={a}
              onAfterAction={() => move(1)}
              readOnly={readOnly}
              readOnlyTip={readOnlyTip}
              onOpenWorkflows={onOpenWorkflows}
            />
          ) : view === "trail" ? (
            <Trail entries={trail} />
          ) : job ? (
            <div className="space-y-6">
              {job.summary && <Rich text={job.summary} />}
              {(job.status === "running" || job.status === "queued") && (
                <p className="flex items-center gap-2 text-[15px] text-[var(--w-ink-2)]">
                  <Loader2 className="size-4 animate-spin" />
                  {job.progress || "Starting"}
                </p>
              )}
              {job.checklist.length > 0 && <JobChecklist job={job} />}
              {job.pieces
                .filter((p) => p.status === "prepared")
                .map((p) => (
                  <Piece key={`${job.job_id}:${p.n}`} job={job} piece={p} onJob={a.put} onStep={a.step(job.job_id)} />
                ))}
              {job.pieces.every((p) => p.status !== "prepared") && !["queued", "running", "working", "in_progress", "starting"].includes((job.status ?? "").trim().toLowerCase()) && (
                <p className="t-read text-[var(--w-ink-2)]">Nothing in this job needs a decision.</p>
              )}
            </div>
          ) : item ? (
            <div className="space-y-5">
              {actedEntry && isHistory && (
                <div className="well flex flex-wrap items-center justify-between gap-3 px-4 py-3" data-testid="history-reopen-banner">
                  <div className="text-[14px]">
                    <span className="font-semibold text-[var(--w-ink)]">{actedEntry.label}</span>
                    {actedEntry.until && <span className="ml-1.5 text-[var(--w-ink-2)]">{" "}until {at(actedEntry.until)}</span>}
                  </div>
                  {onReopenItem && (
                    <button
                      type="button"
                      className="btn btn-primary btn-sm"
                      onClick={() => void onReopenItem(rowOf({ acted: actedEntry }, "history"))}
                    >
                      <RotateCcw className="size-3.5" />
                      {actedEntry.status === "snoozed" ? "Un-snooze" : "Reopen"}
                    </button>
                  )}
                </div>
              )}
              <Item key={item.item_id} item={item} onStep={a.step(item.item_id)} onGone={handleItemGone} />
              <section className="well flex flex-wrap items-center gap-3 px-4 py-3">
                <PreparedFeedback item={item} />
              </section>
            </div>
          ) : null}
        </SafeBoundary>
      </div>
    </div>
  );
}

function MobileInspectorSheet({
  a,
  open,
  onClose,
  idx,
  count,
  move,
  onReopenItem,
  isHistory,
  readOnly,
  readOnlyTip,
  onOpenWorkflows,
}: {
  a: ReturnType<typeof useAssist>;
  open: Sel | null;
  onClose: () => void;
  idx: number;
  count: number;
  move: (d: number) => void;
  onReopenItem?: (r: TRow) => Promise<void> | void;
  isHistory?: boolean;
  readOnly?: boolean;
  readOnlyTip?: string;
  onOpenWorkflows?: () => void;
}) {
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });
  const hasEntity = Boolean(
    open &&
      ((open.kind === "job" && a.job(open.id)) ||
        (open.kind === "item" && a.item(open.id)) ||
        (open.kind === "suggestion" && a.suggestion(open.id))),
  );
  return (
    <Dialog.Root open={hasEntity} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-40 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          ref={glass}
          data-dir="w"
          className="wn glass sheet fixed inset-y-3 right-3 z-50 flex w-[min(720px,calc(100%-24px))] flex-col overflow-hidden rounded-[var(--r-sheet)]"
        >
          <Dialog.Title className="sr-only">Assist detail</Dialog.Title>
          <Dialog.Description className="sr-only">The item&apos;s work, its chain of custody, and what you can do with it.</Dialog.Description>
          {open && hasEntity && (
            <div className="min-h-0 flex-1 overflow-y-auto">
              <DetailContent
                a={a}
                open={open}
                idx={idx}
                count={count}
                move={move}
                onClose={onClose}
                onReopenItem={onReopenItem}
                isHistory={isHistory}
                readOnly={readOnly}
                readOnlyTip={readOnlyTip}
                onOpenWorkflows={onOpenWorkflows}
              />
            </div>
          )}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}

type LogSub = "work" | "actions" | "scorecard" | "audit";
type LogKindFilter = "all" | "ask" | "autopilot" | "action" | "write";

function dayHeading(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "Earlier";
  const tz = "America/Toronto";
  const fmtDay = (x: Date) => new Intl.DateTimeFormat("en-CA", { year: "numeric", month: "2-digit", day: "2-digit", timeZone: tz }).format(x);
  const key = fmtDay(d);
  const now = new Date();
  if (key === fmtDay(now)) return "Today";
  if (key === fmtDay(new Date(now.getTime() - 86400_000))) return "Yesterday";
  return new Intl.DateTimeFormat("en-CA", { weekday: "short", month: "short", day: "numeric", timeZone: tz }).format(d);
}

function LogTab() {
  const me = useMe();
  const { data: area, error, retry } = useRead<AutopilotArea>("/api/autopilot", (signal) => getAutopilot(signal));
  const [sub, setSub] = useState<LogSub>("work");
  const [kindFilter, setKindFilter] = useState<LogKindFilter>("all");
  const [query, setQuery] = useState("");
  const [recordFilter, setRecordFilter] = useState<string>("");
  useEffect(() => {
    if (typeof window === "undefined") return;
    const rec = new URLSearchParams(window.location.search).get("record")?.trim() ?? "";
    if (rec) setRecordFilter(rec);
  }, []);
  const workKey = workLogPath({ record: recordFilter || undefined, limit: 80 });
  const work = useRead<WorkLogPage>(workKey, (signal) => getWorkLog({ record: recordFilter || undefined, limit: 80 }, signal));
  const actions = useRead<ActionsLog>("/api/actions/log", (signal) => getActionsLog(signal), sub === "actions");
  useEffect(() => {
    if (sub === "work") prefetchAssistTab?.("actions");
  }, [sub]);
  const events = work.data?.events ?? [];
  const groupedWork = useMemo(() => {
    const q = query.trim().toLowerCase();
    const filtered = events.filter((e) => {
      if (kindFilter !== "all" && e.kind !== kindFilter) return false;
      if (!q) return true;
      return `${e.title ?? ""} ${e.thread_name ?? ""} ${e.reader_name ?? ""} ${(e.people ?? []).join(" ")}`.toLowerCase().includes(q);
    });
    const byDay: { day: string; rows: { e: typeof filtered[number]; count: number }[] }[] = [];
    for (const e of filtered) {
      const day = dayHeading(e.at);
      let bucket = byDay[byDay.length - 1];
      if (!bucket || bucket.day !== day) {
        bucket = { day, rows: [] };
        byDay.push(bucket);
      }
      const prev = bucket.rows[bucket.rows.length - 1];
      const sameTitle = prev && (prev.e.thread_name || prev.e.title) === (e.thread_name || e.title) && prev.e.kind === e.kind && prev.e.verb === e.verb;
      if (sameTitle) prev.count += 1;
      else bucket.rows.push({ e, count: 1 });
    }
    return byDay;
  }, [events, kindFilter, query]);
  const isOwner = Boolean(area?.owner ?? me.owner);
  const options: readonly (readonly [LogSub, string])[] = isOwner
    ? [
        ["work", "Activity"],
        ["actions", "Sent & prepared"],
        ["scorecard", "Scorecard & time saved"],
        ["audit", "Audit"],
      ]
    : [
        ["work", "Activity"],
        ["actions", "Sent & prepared"],
        ["scorecard", "Scorecard & time saved"],
      ];
  const actionEntries =
    (
      actions.data as {
        entries?: Array<{
          id?: string;
          at?: string;
          kind?: string;
          status?: string;
          subject?: string;
          title?: string;
          to?: string[];
          channel?: string;
          summary?: string;
        }>;
      } | null
    )?.entries ?? [];

  return (
    <div className="space-y-5" data-testid="assist-log-tab">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <SlideSeg label="Log view" value={sub} onChange={setSub} options={options} />
        {sub === "work" && (
          <div className="flex flex-wrap items-center gap-2">
            <label className="relative flex h-8 items-center">
              <Search className="pointer-events-none absolute left-2.5 size-3.5 text-muted" aria-hidden />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search activity..."
                aria-label="Search activity"
                className="h-8 w-52 rounded-lg border border-border bg-bg pl-8 pr-3 text-[13px] text-fg outline-none placeholder:text-faint focus:border-border-strong"
              />
            </label>
            {recordFilter && (
              <span className="inline-flex items-center gap-2 rounded-md border border-border bg-surface px-2.5 py-1 text-[12.5px] text-fg">
                <span>
                  Record: <strong className="font-medium">{recordFilter}</strong>
                </span>
                <button
                  type="button"
                  onClick={() => setRecordFilter("")}
                  className="text-muted hover:text-fg cursor-pointer"
                  aria-label="Clear record filter"
                >
                  Clear
                </button>
              </span>
            )}
          </div>
        )}
      </div>

      {sub === "work" && (
        <SafeBoundary label="Activity log">
          <div className="flex flex-wrap items-center gap-1.5 pb-1" role="group" aria-label="Filter activity">
            {([
              ["all", "Everything"],
              ["autopilot", "Assist"],
              ["ask", "Ask"],
              ["action", "Messages"],
              ["write", "Approvals"],
            ] as const).map(([k, label]) => (
              <button
                key={k}
                type="button"
                aria-pressed={kindFilter === k}
                onClick={() => setKindFilter(k)}
                className={`h-7 rounded-md px-2.5 text-[12.5px] font-medium transition-colors cursor-pointer ${
                  kindFilter === k ? "bg-surface-2 text-fg" : "text-muted hover:bg-hover hover:text-fg"
                }`}
              >
                {label}
              </button>
            ))}
          </div>
          {!work.data && !work.error ? (
            <Pending label="Reading your activity" />
          ) : work.error ? (
            <LoadProblem message={plainError(work.error)} onRetry={work.retry} />
          ) : groupedWork.length === 0 ? (
            <p className="py-6 text-[14px] text-[var(--w-ink-2)]">
              {recordFilter
                ? `No activity entries found for ${recordFilter}.`
                : query.trim()
                  ? "Nothing matches that search."
                  : "What you and Assist do appears here, newest first."}
            </p>
          ) : (
            <div className="space-y-5" data-testid="work-log-list">
              {groupedWork.map(({ day, rows }) => (
                <section key={day} className="space-y-1">
                  <h3 className="px-3.5 text-[12px] font-semibold tracking-[0.02em] text-muted">{day}</h3>
                  <ul className="divide-y divide-border/50">
                    {rows.map(({ e, count }) => (
                      <WorkLogRow key={e.seq} e={e} repeatCount={count} onChanged={work.retry} showWho={isOwner} />
                    ))}
                  </ul>
                </section>
              ))}
            </div>
          )}
        </SafeBoundary>
      )}

      {sub === "actions" && (
        <SafeBoundary label="Actions log">
          {!actions.data && !actions.error ? (
            <Pending label="Reading actions log" />
          ) : actions.error ? (
            <LoadProblem message={plainError(actions.error)} onRetry={actions.retry} />
          ) : actionEntries.length === 0 ? (
            <p className="py-6 text-[14px] text-[var(--w-ink-2)]">No messages or tasks have been sent or prepared through Assist yet.</p>
          ) : (
            <ul className="divide-y divide-border/60" data-testid="actions-log-list">
              {actionEntries.map((entry, idx) => (
                <li
                  key={entry.id ?? idx}
                  className="flex min-w-0 flex-wrap items-center justify-between gap-3 overflow-hidden rounded-[10px] px-3.5 py-3 text-[14px] transition-colors hover:bg-hover"
                >
                  <div className="min-w-0 flex-1 overflow-hidden">
                    <span className="block min-w-0 break-words [overflow-wrap:anywhere] font-medium text-fg">
                      {entry.subject || entry.title || entry.summary || entry.kind || "Action"}
                    </span>
                    {(entry.to ?? []).length > 0 && (
                      <span className="mt-0.5 block min-w-0 break-words [overflow-wrap:anywhere] text-[12px] text-muted">
                        To {(entry.to ?? []).join(", ")}
                      </span>
                    )}
                  </div>
                  <div className="flex shrink-0 items-center gap-2.5">
                    {entry.status && <span className="rounded-md bg-surface-2 px-2 py-0.5 text-[11.5px] font-medium text-muted">{entry.status}</span>}
                    {entry.at && <span className="t-meta tabular-nums">{at(entry.at)}</span>}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </SafeBoundary>
      )}

      {sub === "scorecard" && (
        <SafeBoundary label="Scorecard and time saved">
          <div className="space-y-4">
            <AutopilotScorecardPanel days={14} />
            <TimeSavedPanel everyone={isOwner} />
            <p className="text-[13px] text-[var(--w-ink-3)]">Figures update automatically as Assist prepares and completes work.</p>
          </div>
        </SafeBoundary>
      )}

      {sub === "audit" && isOwner && (
        <SafeBoundary label="Audit log">
          {error ? (
            <LoadProblem message={plainError(error)} busy={noticeKind(error) === "busy"} onRetry={retry} />
          ) : !area ? (
            <Pending label="Reading audit log" />
          ) : (
            <AuditView area={area} filters={NO_FILTERS} />
          )}
        </SafeBoundary>
      )}
    </div>
  );
}

function SwitchesTab() {
  const { data: area, error, retry, at: storedAt } = useRead<AutopilotArea>("/api/autopilot", (signal) => getAutopilot(signal));
  useStaleRefresh(area?.stale_since, retry);
  useEffect(() => {
    if (viewingAs()) return;
    const c = new AbortController();
    getTeamsConnection(c.signal).catch(() => undefined);
    getRecurring(c.signal).catch(() => undefined);
    return () => c.abort();
  }, []);
  if (error) return <LoadProblem message={plainError(error)} busy={noticeKind(error) === "busy"} onRetry={retry} />;
  if (!area) return <Pending page label="Reading your switches" />;
  return (
    <>
      <div className="mx-auto w-full max-w-[820px]">
        {storedAt !== null ? (
          <StoredAge at={storedAt} className="pb-1" />
        ) : (
          <StaleNote since={area.stale_since} readAt={area.read_at} className="mb-2" />
        )}
        <FeedNote feed="autopilot" className="mb-2 text-[14px] text-[var(--w-amber)]" />
      </div>
      <AutopilotView area={area} onReload={retry} />
    </>
  );
}
