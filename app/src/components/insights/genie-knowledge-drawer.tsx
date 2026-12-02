"use client";

import {
  AlertTriangle,
  ArrowUpRight,
  BookOpen,
  Check,
  CheckCircle2,
  Code2,
  Database,
  ListChecks,
  Loader2,
  Network,
  Plus,
  Search,
  ShieldCheck,
  Sparkles,
  Trash2,
  X,
} from "@/lib/icons";
import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { deriveTrustTier } from "@/components/insights/glass-box-helpers";
import { GENIE_INSTRUCTIONS_LOCAL_KEY } from "@/components/insights/genie-space-drawer";
import { forgetMemory, getMemory, saveMemory } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { formatDateTime } from "@/lib/format";
import type { InsightInfo, InsightList, MemoryItem } from "@/lib/types";

export const GENIE_SESSION_INSTRUCTION_KEY = "plx.genie.session.instruction.v1";
const BENCHMARKS_KEY = "plx.insights.benchmarks.v2";

export type KnowledgeDrawerTab = "measures" | "assets" | "instructions" | "benchmarks";
export type AssetFilter = "all" | "verified" | "adhoc";

interface WorkspaceRule {
  id: string;
  memoryId?: number;
  text: string;
  source: "server" | "local";
}

export interface BuiltInDomainRule {
  id: string;
  category: string;
  title: string;
  detail: string;
}

export const BUILT_IN_DOMAIN_RULES: readonly BuiltInDomainRule[] = [
  {
    id: "dual-currency",
    category: "Currency",
    title: "Dual CAD and USD reporting",
    detail: "Separate CAD and USD ledgers instead of silently summing mixed currencies; show functional currency plus attributed reference FX.",
  },
  {
    id: "erp-basis",
    category: "ERP",
    title: "Business Central and Sage functional basis",
    detail: "Attribute every monetary figure to its ERP functional currency ledger (Business Central or Sage ERP) and disclose live vs reference FX.",
  },
  {
    id: "exclusions",
    category: "Hygiene",
    title: "Explicit exclusions disclosure",
    detail: "Exclude cancelled POs, voided invoices, and draft documents by default and list excluded row counts in the calculation panel.",
  },
  {
    id: "mtd-comparison",
    category: "Calendar",
    title: "Partial month-to-date caveat",
    detail: "Compare open month-to-date periods against completed prior months with an explicit partial-period label rather than raw drop percentages.",
  },
];

const QUICK_RULE_TEMPLATES = [
  "Fiscal year starts Jan 1; exclude cancelled POs from late counts.",
  "Always split CAD and USD amounts; never sum mixed currencies.",
  "Group supplier lead times by actual receipt date against promised date.",
] as const;

export interface BenchmarkHealthSummary {
  totalChecks: number;
  verifiedCount: number;
  flaggedCount: number;
  ranCount: number;
  uncheckedCount: number;
  passRatePct: number | null;
  recentVerdicts: Array<{ id: string; label: string; status: "verified" | "flagged"; at: string }>;
}

export function loadSessionInstruction(): string {
  if (typeof window === "undefined") return "";
  try {
    return window.sessionStorage.getItem(GENIE_SESSION_INSTRUCTION_KEY) ?? "";
  } catch {
    return "";
  }
}

export function saveSessionInstruction(value: string): void {
  if (typeof window === "undefined") return;
  try {
    const clean = value.trim();
    if (clean) window.sessionStorage.setItem(GENIE_SESSION_INSTRUCTION_KEY, clean);
    else window.sessionStorage.removeItem(GENIE_SESSION_INSTRUCTION_KEY);
  } catch {
    // ignore storage quota errors
  }
}

function loadLocalRules(): WorkspaceRule[] {
  if (typeof window === "undefined") return [];
  try {
    const raw = window.localStorage.getItem(GENIE_INSTRUCTIONS_LOCAL_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw) as unknown;
    if (!Array.isArray(parsed)) return [];
    return parsed
      .filter((x): x is { id: string; text: string } => Boolean(x && typeof x === "object" && typeof (x as { text?: unknown }).text === "string"))
      .map((x) => ({ id: x.id, text: x.text, source: "local" as const }));
  } catch {
    return [];
  }
}

function saveLocalRules(items: WorkspaceRule[]): void {
  if (typeof window === "undefined") return;
  try {
    const localOnly = items.filter((i) => i.source === "local").map(({ id, text }) => ({ id, text }));
    window.localStorage.setItem(GENIE_INSTRUCTIONS_LOCAL_KEY, JSON.stringify(localOnly));
  } catch {
    // ignore storage quota errors
  }
}

/** Pure: summarize stored benchmark checks and accuracy verdicts without fabricating verified counts. */
export function summarizeBenchmarkHealth(list: InsightList): BenchmarkHealthSummary {
  const measures = list.measures ?? [];
  const labelById = new Map<string, string>();
  for (const m of measures) {
    labelById.set(`measure_check_${m.id}`, m.name);
  }
  for (const it of list.items) {
    labelById.set(`tile_check_${it.id}`, it.title);
    if (it.measure?.id) {
      labelById.set(`measure_check_${it.measure.id}`, it.measure.name || it.title);
    }
  }

  let customCount = 0;
  const verdicts: Record<string, { status: "verified" | "flagged"; at: string }> = {};
  let ranCount = 0;

  if (typeof window !== "undefined") {
    try {
      const raw = window.localStorage.getItem(BENCHMARKS_KEY);
      if (raw) {
        const parsed = JSON.parse(raw) as {
          custom?: Array<{ id?: string; question?: string }>;
          verdicts?: Record<string, { status?: string; at?: string }>;
          runs?: Record<string, { ranAt?: string }>;
        } | null;
        if (Array.isArray(parsed?.custom)) {
          customCount = parsed.custom.length;
          for (const c of parsed.custom) {
            if (c?.id && c?.question) labelById.set(c.id, c.question);
          }
        }
        if (parsed?.verdicts && typeof parsed.verdicts === "object") {
          for (const [k, v] of Object.entries(parsed.verdicts)) {
            if (v && (v.status === "verified" || v.status === "flagged")) {
              verdicts[k] = { status: v.status, at: typeof v.at === "string" ? v.at : "" };
            }
          }
        }
        if (parsed?.runs && typeof parsed.runs === "object") {
          ranCount = Object.keys(parsed.runs).length;
        }
      }
    } catch {
      // ignore malformed storage
    }
  }

  const entries = Object.entries(verdicts);
  const verifiedCount = entries.filter(([, v]) => v.status === "verified").length;
  const flaggedCount = entries.filter(([, v]) => v.status === "flagged").length;
  const judgedCount = verifiedCount + flaggedCount;
  const totalChecks = Math.max(measures.length + customCount, judgedCount);
  const uncheckedCount = Math.max(0, totalChecks - judgedCount);
  const passRatePct = judgedCount > 0 ? Math.round((verifiedCount / judgedCount) * 100) : null;

  const recentVerdicts = entries
    .map(([id, v]) => ({
      id,
      label: labelById.get(id) ?? id.replace(/^(?:measure_check_|tile_check_)/, "").replace(/_/g, " "),
      status: v.status,
      at: v.at,
    }))
    .sort((a, b) => (b.at || "").localeCompare(a.at || ""))
    .slice(0, 6);

  return {
    totalChecks,
    verifiedCount,
    flaggedCount,
    ranCount,
    uncheckedCount,
    passRatePct,
    recentVerdicts,
  };
}

/**
 * Databricks Nov-2026 Genie Knowledge Store & Benchmarks Drawer.
 * 4 pillars:
 * 1. Metric Views & Governed Measures
 * 2. Trusted Assets (Verified SQL vs Ad-hoc SQL with 1-click Inspect)
 * 3. Agent Instructions & Domain Rules (+ local session custom instruction note)
 * 4. Benchmarks & Eval Health (+ Run benchmark check jump)
 */
export function GenieKnowledgeDrawer({
  open,
  onClose,
  list,
  canvasItems = [],
  onRunQuestion,
  onJumpToTile,
  onInspectTile,
  onOpenOntology,
  onOpenBenchmarks,
  sessionInstruction = "",
  onSessionInstructionChange,
  initialTab = "measures",
  advanced = false,
}: {
  open: boolean;
  onClose: () => void;
  list: InsightList;
  canvasItems?: readonly InsightInfo[];
  onRunQuestion: (question: string) => void;
  onJumpToTile: (tileId: string) => void;
  onInspectTile: (tileId: string) => void;
  onOpenOntology: () => void;
  onOpenBenchmarks: () => void;
  sessionInstruction?: string;
  onSessionInstructionChange?: (next: string) => void;
  initialTab?: KnowledgeDrawerTab;
  /** Owner/Team readers: source tables and the Definitions / Accuracy checks tabs. */
  advanced?: boolean;
}) {
  const [mounted, setMounted] = useState(false);
  const [tab, setTab] = useState<KnowledgeDrawerTab>(initialTab);
  const [measureQuery, setMeasureQuery] = useState("");
  const [assetFilter, setAssetFilter] = useState<AssetFilter>("all");
  const [sessionDraft, setSessionDraft] = useState(sessionInstruction);
  const [sessionSavedNotice, setSessionSavedNotice] = useState<string | null>(null);
  const [rules, setRules] = useState<WorkspaceRule[]>([]);
  const [memoryAvailable, setMemoryAvailable] = useState<boolean | null>(null);
  const [loadingRules, setLoadingRules] = useState(false);
  const [ruleDraft, setRuleDraft] = useState("");
  const [savingRule, setSavingRule] = useState(false);
  const [ruleError, setRuleError] = useState<string | null>(null);

  useEffect(() => setMounted(true), []);
  useEffect(() => {
    if (open) {
      setSessionDraft(sessionInstruction);
      setSessionSavedNotice(null);
    }
  }, [open, sessionInstruction]);

  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [open, onClose]);

  useEffect(() => {
    if (!open) return;
    const ctl = new AbortController();
    setLoadingRules(true);
    setRuleError(null);
    const local = loadLocalRules();
    if (typeof getMemory !== "function") {
      setMemoryAvailable(false);
      setRules(local);
      setLoadingRules(false);
      return;
    }
    getMemory(ctl.signal)
      .then((res) => {
        if (ctl.signal.aborted) return;
        setMemoryAvailable(Boolean(res?.available));
        const serverRules: WorkspaceRule[] = (res?.items ?? [])
          .filter((m: MemoryItem) => m.kind === "instruction" || m.kind === "preference")
          .map((m: MemoryItem) => ({
            id: `mem-${m.id}`,
            memoryId: m.id,
            text: m.text,
            source: "server" as const,
          }));
        setRules([...serverRules, ...local]);
      })
      .catch(() => {
        if (ctl.signal.aborted) return;
        setMemoryAvailable(false);
        setRules(local);
      })
      .finally(() => {
        if (!ctl.signal.aborted) setLoadingRules(false);
      });
    return () => ctl.abort();
  }, [open]);

  const measures = list.measures ?? [];
  const filteredMeasures = useMemo(() => {
    const q = measureQuery.trim().toLowerCase();
    if (!q) return measures;
    return measures.filter((m) =>
      `${m.name} ${m.definition} ${m.owner} ${advanced ? m.source : ""} ${(m.dimensions ?? []).join(" ")}`.toLowerCase().includes(q),
    );
  }, [measures, measureQuery, advanced]);

  const canvasIdSet = useMemo(() => new Set(canvasItems.map((c) => c.id)), [canvasItems]);
  const assetPool = useMemo(() => {
    const items = canvasItems.length > 0 ? [...canvasItems] : [...list.items];
    // Include any non-canvas items after canvas tiles so users see the whole picture cleanly
    if (canvasItems.length > 0) {
      for (const it of list.items) {
        if (!canvasIdSet.has(it.id)) items.push(it);
      }
    }
    return items;
  }, [canvasItems, list.items, canvasIdSet]);

  // Trusted only when the nightly check matched this definition: the tile badge's own tier
  const checkById = useMemo(
    () => new Map(measures.flatMap((m) => (m.checked ? [[m.id, m.checked] as const] : []))),
    [measures],
  );
  const tierOf = (it: InsightInfo) => deriveTrustTier(it, it.measure ? checkById.get(it.measure.id) : null);
  const isTrusted = (it: InsightInfo) => tierOf(it).kind === "verified_measure";
  const verifiedAssetsCount = useMemo(() => assetPool.filter(isTrusted).length, [assetPool, checkById]); // eslint-disable-line react-hooks/exhaustive-deps
  const adhocAssetsCount = assetPool.filter((it) => !it.measure).length;
  const unverifiedMeasureCount = assetPool.length - verifiedAssetsCount - adhocAssetsCount;

  const filteredAssets = useMemo(() => {
    if (assetFilter === "verified") return assetPool.filter(isTrusted);
    if (assetFilter === "adhoc") return assetPool.filter((it) => !it.measure);
    return assetPool;
  }, [assetPool, assetFilter, checkById]); // eslint-disable-line react-hooks/exhaustive-deps

  const benchmarkHealth = useMemo(() => summarizeBenchmarkHealth(list), [list, open]);

  if (!open || !mounted) return null;

  const findTileForMeasure = (id: string): InsightInfo | undefined =>
    list.items.find((it) => it.measure?.id === id || it.id === `measure_${id}`);

  const saveSessionNote = () => {
    const clean = sessionDraft.trim();
    saveSessionInstruction(clean);
    onSessionInstructionChange?.(clean);
    setSessionSavedNotice(clean ? "Appended to Genie queries for this session." : "Session instruction cleared.");
  };

  const clearSessionNote = () => {
    setSessionDraft("");
    saveSessionInstruction("");
    onSessionInstructionChange?.("");
    setSessionSavedNotice("Session instruction cleared.");
  };

  const addWorkspaceRule = async (rawText: string) => {
    const text = rawText.trim();
    if (!text || savingRule) return;
    setSavingRule(true);
    setRuleError(null);
    try {
      if (memoryAvailable && typeof saveMemory === "function") {
        const saved = await saveMemory({ kind: "instruction", text });
        setRules((prev) => [{ id: `mem-${saved.id}`, memoryId: saved.id, text: saved.text, source: "server" }, ...prev]);
      } else {
        const nextItem: WorkspaceRule = { id: `local-${Date.now()}`, text, source: "local" };
        setRules((prev) => {
          const next = [nextItem, ...prev];
          saveLocalRules(next);
          return next;
        });
      }
      setRuleDraft("");
    } catch (err) {
      const nextItem: WorkspaceRule = { id: `local-${Date.now()}`, text, source: "local" };
      setRules((prev) => {
        const next = [nextItem, ...prev];
        saveLocalRules(next);
        return next;
      });
      setRuleDraft("");
      setRuleError(`Saved for this workspace (${plainError(err)})`);
    } finally {
      setSavingRule(false);
    }
  };

  const removeWorkspaceRule = async (rule: WorkspaceRule) => {
    setRuleError(null);
    if (rule.source === "server" && rule.memoryId !== undefined && typeof forgetMemory === "function") {
      try {
        await forgetMemory(rule.memoryId);
      } catch (err) {
        setRuleError(plainError(err));
        return;
      }
    }
    setRules((prev) => {
      const next = prev.filter((r) => r.id !== rule.id);
      saveLocalRules(next);
      return next;
    });
  };

  const drawerTree = (
    <div data-dir="w" className="contents">
      <div
        className="fixed inset-0 z-50 flex justify-end bg-black/50 backdrop-blur-xs"
        role="dialog"
        aria-modal="true"
        aria-label="Knowledge Store"
        data-testid="genie-knowledge-drawer"
        onClick={(e) => {
          if (e.target === e.currentTarget) onClose();
        }}
      >
        <div
          style={{ backgroundColor: "var(--bg, #ffffff)" }}
          className="flex h-full w-full max-w-[560px] flex-col border-l border-border-strong bg-bg shadow-2xl"
        >
          {/* Header */}
          <div className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
            <div className="min-w-0 space-y-0.5">
              <h2 className="flex items-center gap-2 text-[15px] font-semibold tracking-[-0.015em] text-fg">
                <BookOpen className="size-4 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                Knowledge Store
              </h2>
              <p className="text-[12px] text-muted">
                What the question box knows: the agreed measures and which ones the nightly check matched, the instructions it follows, and the accuracy checks.
              </p>
            </div>
            <button
              type="button"
              onClick={onClose}
              aria-label="Close Knowledge Store"
              data-testid="knowledge-close-btn"
              className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-hover hover:text-fg cursor-pointer"
            >
              <X className="size-4" strokeWidth={2} aria-hidden />
            </button>
          </div>

          {/* 4-Pillar Live Metrics Strip */}
          <div className="grid grid-cols-4 divide-x divide-border border-b border-border bg-surface/40 px-2 py-2.5 text-center">
            <div className="px-1.5">
              <div className="text-[15px] font-semibold text-fg tabular-nums" data-testid="knowledge-count-measures">
                {measures.length}
              </div>
              <div className="text-[10.5px] text-muted">Measures</div>
            </div>
            <div className="px-1.5">
              <div className="text-[15px] font-semibold text-fg tabular-nums" data-testid="knowledge-count-verified-assets">
                {verifiedAssetsCount}/{assetPool.length}
              </div>
              <div className="text-[10.5px] text-muted">Trusted</div>
            </div>
            <div className="px-1.5">
              <div className="text-[15px] font-semibold text-fg tabular-nums" data-testid="knowledge-count-rules">
                {BUILT_IN_DOMAIN_RULES.length + rules.length + (sessionInstruction.trim() ? 1 : 0)}
              </div>
              <div className="text-[10.5px] text-muted">Active rules</div>
            </div>
            <div className="px-1.5">
              {/* the nightly number check's own result per measure (the server's word), not
                  the Accurate clicks kept in this browser */}
              <div
                className="text-[15px] font-semibold text-fg tabular-nums"
                data-testid="knowledge-count-eval"
                title="Agreed measures whose figures matched the database in the last nightly number check"
              >
                {measures.filter((m) => m.checked?.status === "trusted").length}/{measures.length}
              </div>
              <div className="text-[10.5px] text-muted">Matched nightly</div>
            </div>
          </div>

          {/* 4-Pillar Tabs */}
          <div className="border-b border-border px-4 py-2.5">
            <div
              role="tablist"
              aria-label="Knowledge Store pillars"
              className="grid grid-cols-4 gap-1 rounded-lg border border-border bg-surface/50 p-0.5"
            >
              {(
                [
                  { id: "measures", label: "Metric Views" },
                  { id: "assets", label: "Trusted figures" },
                  { id: "instructions", label: "Instructions" },
                  { id: "benchmarks", label: "Benchmarks" },
                ] as const
              ).map((t) => (
                <button
                  key={t.id}
                  type="button"
                  role="tab"
                  aria-selected={tab === t.id}
                  onClick={() => setTab(t.id)}
                  data-testid={`knowledge-tab-${t.id}`}
                  className={cn(
                    "whitespace-nowrap rounded-md px-2 py-1.5 text-[11.5px] font-medium transition-colors cursor-pointer",
                    tab === t.id ? "bg-bg text-fg shadow-xs" : "text-muted hover:text-fg",
                  )}
                >
                  {t.label}
                </button>
              ))}
            </div>
          </div>

          {/* Body */}
          <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
            {/* Pillar 1: Metric Views & Governed Measures */}
            {tab === "measures" && (
              <div className="space-y-3" data-testid="knowledge-pane-measures">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <p className="text-[12px] text-muted">
                    {measures.length} governed {measures.length === 1 ? "measure" : "measures"} shared across Ask and canvas charts.
                  </p>
                  {advanced ? (
<button
                    type="button"
                    onClick={() => {
                      onClose();
                      onOpenOntology();
                    }}
                    data-testid="knowledge-open-ontology-btn"
                    className="inline-flex h-7 items-center gap-1.5 rounded-md border border-border bg-surface px-2.5 text-[11.5px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                  >
                    <Network className="size-3.5 text-accent" strokeWidth={2} aria-hidden />
                    Measures &amp; Lineage
                  </button>
) : (
<span className="text-[11.5px] text-muted" data-testid="knowledge-plain-note">Each figure's definition is the plain line shown with it.</span>
)}
                </div>

                <label className="flex h-8 items-center gap-2 rounded-lg border border-border bg-bg px-2.5 text-[12.5px] focus-within:border-border-strong">
                  <Search className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                  <input
                    type="text"
                    value={measureQuery}
                    onChange={(e) => setMeasureQuery(e.target.value)}
                    placeholder="Search governed measures, owners, or source tables"
                    aria-label="Search governed measures"
                    data-testid="knowledge-measures-search"
                    className="min-w-0 flex-1 bg-transparent text-fg outline-none placeholder:text-faint"
                  />
                </label>

                {filteredMeasures.length === 0 ? (
                  <p className="py-4 text-center text-[12.5px] text-muted">
                    No governed measure matches that search.
                  </p>
                ) : (
                  <ul className="divide-y divide-border/70 border-y border-border/70">
                    {filteredMeasures.map((m) => {
                      const tile = findTileForMeasure(m.id);
                      return (
                        <li key={m.id} className="space-y-1.5 py-3 text-[12.5px]">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="inline-flex items-center gap-1.5 font-medium text-fg">
                              <ShieldCheck className="size-3.5 shrink-0 text-ok" strokeWidth={2.1} aria-hidden />
                              {m.name}
                            </span>
                            <span className="text-[11px] text-faint">
                              {m.owner} · {m.unit}
                            </span>
                          </div>
                          <p className="text-[12px] leading-5 text-muted">{m.definition}</p>
                          <div className="flex flex-wrap items-center justify-between gap-2 text-[11.5px]">
                            {advanced ? (
                              <span className="inline-flex items-center gap-1 font-mono text-faint">
                                <Database className="size-3 shrink-0" aria-hidden />
                                {m.source}
                              </span>
                            ) : (
                              <span />
                            )}
                            <div className="flex items-center gap-2.5">
                              {tile && (
                                <button
                                  type="button"
                                  onClick={() => {
                                    onJumpToTile(tile.id);
                                    onClose();
                                  }}
                                  className="text-accent hover:underline cursor-pointer"
                                >
                                  Open tile
                                </button>
                              )}
                              {m.ask && (
                                <button
                                  type="button"
                                  onClick={() => {
                                    if (m.ask) onRunQuestion(m.ask);
                                    onClose();
                                  }}
                                  className="inline-flex items-center gap-0.5 font-medium text-fg hover:underline cursor-pointer"
                                >
                                  <span>Ask now</span>
                                  <ArrowUpRight className="size-3" aria-hidden />
                                </button>
                              )}
                            </div>
                          </div>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            )}

            {/* Pillar 2: Trusted Assets (Verified SQL vs Ad-hoc SQL) */}
            {tab === "assets" && (
              <div className="space-y-3" data-testid="knowledge-pane-assets">
                <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/80 bg-surface/40 px-3 py-2 text-[12px]">
                  <span className="text-muted">
                    <strong className="font-semibold text-fg">{verifiedAssetsCount}</strong> trusted ·{" "}
                    <strong className="font-semibold text-fg">{unverifiedMeasureCount}</strong> not yet checked ·{" "}
                    <strong className="font-semibold text-fg">{adhocAssetsCount}</strong> custom query
                  </span>
                  <div className="inline-flex items-center gap-1" role="group" aria-label="Filter trusted assets">
                    {(
                      [
                        { id: "all", label: `All (${assetPool.length})` },
                        { id: "verified", label: `Trusted (${verifiedAssetsCount})` },
                        { id: "adhoc", label: `Custom (${adhocAssetsCount})` },
                      ] as const
                    ).map((opt) => (
                      <button
                        key={opt.id}
                        type="button"
                        aria-pressed={assetFilter === opt.id}
                        onClick={() => setAssetFilter(opt.id)}
                        data-testid={`knowledge-assets-filter-${opt.id}`}
                        className={cn(
                          "inline-flex h-6 items-center rounded border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                          assetFilter === opt.id
                            ? "border-fg bg-fg text-bg"
                            : "border-border bg-bg text-muted hover:text-fg",
                        )}
                      >
                        {opt.label}
                      </button>
                    ))}
                  </div>
                </div>

                {filteredAssets.length === 0 ? (
                  <p className="py-4 text-center text-[12.5px] text-muted">
                    No charts match this asset filter.
                  </p>
                ) : (
                  <ul className="divide-y divide-border/70 border-y border-border/70">
                    {filteredAssets.map((it) => {
                      const tier = tierOf(it);
                      const isVerified = tier.kind === "verified_measure";
                      const onCanvas = canvasIdSet.has(it.id);
                      return (
                        <li
                          key={it.id}
                          data-testid={`knowledge-asset-row-${it.id}`}
                          className="flex items-start justify-between gap-3 py-2.5 text-[12.5px]"
                        >
                          <div className="min-w-0 flex-1 space-y-1">
                            <div className="flex flex-wrap items-center gap-1.5">
                              <span className="font-medium text-fg">{it.title}</span>
                              {onCanvas && (
                                <span className="rounded border border-border bg-surface px-1.5 py-0.5 text-[10px] font-medium text-muted">
                                  On canvas
                                </span>
                              )}
                            </div>
                            <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
                              <span
                                className={cn(
                                  "inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-medium",
                                  isVerified
                                    ? "border-ok/35 bg-ok/10 text-ok"
                                    : "border-border bg-surface text-muted",
                                )}
                              >
                                {isVerified ? (
                                  <ShieldCheck className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
                                ) : (
                                  <Code2 className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                                )}
                                {tier.badgeText}
                              </span>
                              <span className="text-faint">
                                {it.measure?.owner || (it.group || "Operations").replace(/^Measures:\s*/i, "")}
                              </span>
                            </div>
                          </div>
                          <button
                            type="button"
                            onClick={() => {
                              onInspectTile(it.id);
                              onClose();
                            }}
                            data-testid={`knowledge-inspect-tile-${it.id}`}
                            className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-border bg-bg px-2.5 text-[11.5px] font-medium text-fg hover:border-border-strong hover:bg-hover cursor-pointer"
                          >
                            <span>Inspect</span>
                            <ArrowUpRight className="size-3 text-muted" strokeWidth={2} aria-hidden />
                          </button>
                        </li>
                      );
                    })}
                  </ul>
                )}
              </div>
            )}

            {/* Pillar 3: Agent Instructions & Domain Rules */}
            {tab === "instructions" && (
              <div className="space-y-4" data-testid="knowledge-pane-instructions">
                {/* Local Session Custom Instruction Note (appended to Genie queries) */}
                <div className="space-y-2 rounded-lg border border-accent/35 bg-accent-soft/45 p-3">
                  <div className="flex items-center justify-between gap-2">
                    <label
                      htmlFor="knowledge-session-instruction"
                      className="inline-flex items-center gap-1.5 text-[12px] font-semibold text-fg"
                    >
                      <Sparkles className="size-3.5 text-accent" strokeWidth={2} aria-hidden />
                      Session custom instruction
                    </label>
                    <span className="text-[11px] text-muted">Appended to Genie queries</span>
                  </div>
                  <textarea
                    id="knowledge-session-instruction"
                    rows={2}
                    value={sessionDraft}
                    onChange={(e) => setSessionDraft(e.target.value)}
                    placeholder="Example: Show CAD first and break out freight separately in answers"
                    data-testid="knowledge-session-instruction-input"
                    className="w-full rounded-md border border-border-strong bg-bg px-2.5 py-1.5 text-[12px] text-fg outline-none placeholder:text-faint focus:border-accent"
                  />
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={saveSessionNote}
                        data-testid="knowledge-session-instruction-save"
                        className="inline-flex h-7 items-center gap-1 rounded-md bg-fg px-2.5 text-[11.5px] font-medium text-bg hover:opacity-90 cursor-pointer"
                      >
                        Apply to session
                      </button>
                      {(sessionDraft.trim() || sessionInstruction.trim()) && (
                        <button
                          type="button"
                          onClick={clearSessionNote}
                          data-testid="knowledge-session-instruction-clear"
                          className="inline-flex h-7 items-center rounded-md border border-border bg-bg px-2 text-[11.5px] text-muted hover:text-fg cursor-pointer"
                        >
                          Clear
                        </button>
                      )}
                    </div>
                    {sessionSavedNotice && (
                      <span
                        role="status"
                        data-testid="knowledge-session-instruction-status"
                        className="inline-flex items-center gap-1 text-[11px] text-ok"
                      >
                        <Check className="size-3 shrink-0" strokeWidth={2.2} aria-hidden />
                        {sessionSavedNotice}
                      </span>
                    )}
                  </div>
                </div>

                {/* Active Built-in Formatting, Currency & ERP Domain Rules */}
                <div className="space-y-2">
                  <h3 className="text-[11.5px] font-semibold uppercase tracking-[0.04em] text-faint">
                    Active ERP and currency rules ({BUILT_IN_DOMAIN_RULES.length})
                  </h3>
                  <ul className="space-y-1.5" data-testid="knowledge-builtin-rules">
                    {BUILT_IN_DOMAIN_RULES.map((rule) => (
                      <li
                        key={rule.id}
                        className="rounded-md border border-border/80 bg-surface/40 px-3 py-2 text-[12px]"
                      >
                        <div className="flex items-center justify-between gap-2">
                          <span className="font-medium text-fg">{rule.title}</span>
                          <span className="rounded border border-border bg-bg px-1.5 py-0.5 text-[10px] font-medium text-muted">
                            {rule.category}
                          </span>
                        </div>
                        <p className="mt-0.5 text-[11.5px] leading-5 text-muted">{rule.detail}</p>
                      </li>
                    ))}
                  </ul>
                </div>

                {/* Persistent Workspace Rules */}
                <div className="space-y-2.5 border-t border-border/70 pt-3">
                  <form
                    onSubmit={(e) => {
                      e.preventDefault();
                      void addWorkspaceRule(ruleDraft);
                    }}
                    className="space-y-2"
                  >
                    <label className="block text-[12px] font-medium text-fg" htmlFor="knowledge-rule-input">
                      Add a saved workspace rule
                    </label>
                    <div className="flex gap-1.5">
                      <input
                        id="knowledge-rule-input"
                        type="text"
                        value={ruleDraft}
                        onChange={(e) => setRuleDraft(e.target.value)}
                        placeholder="Fiscal year starts Jan 1; exclude cancelled POs"
                        data-testid="knowledge-rule-input"
                        className="h-8 min-w-0 flex-1 rounded-md border border-border-strong bg-bg px-2.5 text-[12px] text-fg outline-none placeholder:text-faint focus:border-accent"
                      />
                      <button
                        type="submit"
                        disabled={!ruleDraft.trim() || savingRule}
                        data-testid="knowledge-rule-submit"
                        className="inline-flex h-8 shrink-0 items-center gap-1 rounded-md bg-fg px-3 text-[12px] font-medium text-bg hover:opacity-90 disabled:opacity-45 cursor-pointer"
                      >
                        {savingRule ? <Loader2 className="size-3 animate-spin" aria-hidden /> : <Plus className="size-3.5" strokeWidth={2.2} aria-hidden />}
                        Add
                      </button>
                    </div>
                  </form>

                  {ruleError && (
                    <p className="text-[11.5px] text-late" role="alert">
                      {ruleError}
                    </p>
                  )}

                  <div className="flex flex-wrap gap-1.5">
                    {QUICK_RULE_TEMPLATES.filter((s) => !rules.some((r) => r.text.toLowerCase() === s.toLowerCase())).map((tpl) => (
                      <button
                        key={tpl}
                        type="button"
                        onClick={() => void addWorkspaceRule(tpl)}
                        className="rounded-md border border-border/80 bg-surface/50 px-2 py-1 text-left text-[11px] text-muted hover:border-border-strong hover:text-fg cursor-pointer"
                      >
                        + {tpl}
                      </button>
                    ))}
                  </div>

                  {loadingRules ? (
                    <p className="text-[12px] text-muted">Loading workspace rules...</p>
                  ) : rules.length > 0 ? (
                    <ul className="divide-y divide-border/70 border-y border-border/70" data-testid="knowledge-workspace-rules-list">
                      {rules.map((r) => (
                        <li key={r.id} className="flex items-start justify-between gap-2 py-2 text-[12px]">
                          <div className="min-w-0 flex-1">
                            <p className="text-fg">{r.text}</p>
                            <span className="inline-flex items-center gap-1 text-[10.5px] text-faint">
                              <Check className="size-3 text-ok" strokeWidth={2.2} aria-hidden />
                              {r.source === "server" ? "Synced to workspace" : "Saved for this workspace"}
                            </span>
                          </div>
                          <button
                            type="button"
                            onClick={() => void removeWorkspaceRule(r)}
                            aria-label={`Remove rule: ${r.text}`}
                            className="inline-flex size-6 shrink-0 items-center justify-center rounded text-muted hover:bg-hover hover:text-late cursor-pointer"
                          >
                            <Trash2 className="size-3.5" strokeWidth={2} aria-hidden />
                          </button>
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              </div>
            )}

            {/* Pillar 4: Benchmarks & Eval Health */}
            {tab === "benchmarks" && (
              <div className="space-y-4" data-testid="knowledge-pane-benchmarks">
                <div className="rounded-lg border border-border/80 bg-surface/40 p-3.5 space-y-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="flex items-center gap-1.5 font-semibold text-fg text-[13px]">
                      <ListChecks className="size-4 text-accent" strokeWidth={2} aria-hidden />
                      Governed benchmark suite
                    </div>
                    {advanced ? (
<button
                      type="button"
                      onClick={() => {
                        onClose();
                        onOpenBenchmarks();
                      }}
                      data-testid="knowledge-run-benchmark-btn"
                      className="inline-flex h-7 items-center gap-1.5 rounded-md bg-fg px-3 text-[12px] font-medium text-bg hover:opacity-90 cursor-pointer"
                    >
                      <span>Run benchmark check</span>
                      <ArrowUpRight className="size-3.5" strokeWidth={2} aria-hidden />
                    </button>
) : (
<span className="text-[11.5px] text-muted" data-testid="knowledge-plain-note">Every agreed measure is compared with the database each night; a chart says Trusted only when that check matched.</span>
)}
                  </div>

                  <p className="text-[12px] leading-5 text-muted">
                    Benchmarks evaluate SQL accuracy against governed measures without feeding benchmark answers back into model context.
                  </p>

                  <div className="grid grid-cols-2 gap-2 sm:grid-cols-4 tabular-nums">
                    <div className="rounded-md border border-border bg-bg p-2">
                      <span className="block text-[10.5px] text-faint">Verified</span>
                      <span className="text-[16px] font-semibold text-ok" data-testid="knowledge-bench-verified">
                        {benchmarkHealth.verifiedCount}
                      </span>
                    </div>
                    <div className="rounded-md border border-border bg-bg p-2">
                      <span className="block text-[10.5px] text-faint">Flagged</span>
                      <span className="text-[16px] font-semibold text-late" data-testid="knowledge-bench-flagged">
                        {benchmarkHealth.flaggedCount}
                      </span>
                    </div>
                    <div className="rounded-md border border-border bg-bg p-2">
                      <span className="block text-[10.5px] text-faint">Not checked</span>
                      <span className="text-[16px] font-semibold text-fg" data-testid="knowledge-bench-unchecked">
                        {benchmarkHealth.uncheckedCount}
                      </span>
                    </div>
                    <div className="rounded-md border border-border bg-bg p-2">
                      <span className="block text-[10.5px] text-faint">Pass rate</span>
                      <span className="text-[16px] font-semibold text-fg" data-testid="knowledge-bench-passrate">
                        {benchmarkHealth.passRatePct !== null ? `${benchmarkHealth.passRatePct}%` : "Not run"}
                      </span>
                    </div>
                  </div>
                </div>

                <div className="space-y-2">
                  <h3 className="text-[11.5px] font-semibold uppercase tracking-[0.04em] text-faint">
                    Recent accuracy checks ({benchmarkHealth.recentVerdicts.length})
                  </h3>
                  {benchmarkHealth.recentVerdicts.length === 0 ? (
                    <p className="rounded-md border border-dashed border-border bg-surface/35 px-3 py-4 text-center text-[12px] text-muted">
                      No accuracy checks recorded yet. Mark any chart Accurate or Fix it, or run checks in the Benchmarks tab.
                    </p>
                  ) : (
                    <ul className="divide-y divide-border/70 border-y border-border/70" data-testid="knowledge-bench-recent">
                      {benchmarkHealth.recentVerdicts.map((v) => (
                        <li key={v.id} className="flex items-center justify-between gap-2 py-2 text-[12px]">
                          <div className="min-w-0 flex-1">
                            <span className="block truncate font-medium text-fg">{v.label}</span>
                            {v.at && (
                              <span className="text-[10.5px] text-faint tabular-nums">
                                {formatDateTime(v.at)}
                              </span>
                            )}
                          </div>
                          <span
                            className={cn(
                              "inline-flex shrink-0 items-center gap-1 rounded border px-1.5 py-0.5 text-[10.5px] font-semibold",
                              v.status === "verified"
                                ? "border-ok/35 bg-ok/10 text-ok"
                                : "border-late/35 bg-late/10 text-late",
                            )}
                          >
                            {v.status === "verified" ? (
                              <CheckCircle2 className="size-3" strokeWidth={2.2} aria-hidden />
                            ) : (
                              <AlertTriangle className="size-3" strokeWidth={2.2} aria-hidden />
                            )}
                            {v.status === "verified" ? "Accurate" : "Flagged"}
                          </span>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    </div>
  );

  return createPortal(drawerTree, document.body);
}
