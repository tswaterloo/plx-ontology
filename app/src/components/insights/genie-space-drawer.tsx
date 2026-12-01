"use client";

import {
  ArrowUpRight,
  BookOpen,
  Check,
  Database,
  Loader2,
  Plus,
  Search,
  ShieldCheck,
  Sparkles,
  Trash2,
  X,
} from "@/lib/icons";
import { useEffect, useMemo, useState } from "react";
import { createPortal } from "react-dom";
import { forgetMemory, getMemory, saveMemory } from "@/lib/api";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import type { InsightInfo, InsightList, MemoryItem } from "@/lib/types";

export const GENIE_INSTRUCTIONS_LOCAL_KEY = "plx.genie.instructions.local.v1";

interface InstructionRule {
  id: string;
  memoryId?: number;
  text: string;
  source: "server" | "local";
}

const STARTER_INSTRUCTIONS = [
  "Fiscal year starts Jan 1; exclude cancelled POs from late counts.",
  "Always split CAD and USD amounts; never sum mixed currencies.",
  "Compare month-to-date figures against prior full months with a note.",
  "Group supplier lead times by actual receipt date against promised date.",
] as const;

const FALLBACK_SAMPLE_QUESTIONS: readonly { domain: string; question: string; measureName?: string }[] = [
  { domain: "Finance", question: "Show monthly revenue invoiced over the last 12 months by currency" },
  { domain: "Purchasing", question: "Which suppliers have the most late purchase orders right now?" },
  { domain: "Sales", question: "Top 10 customers by open order value this quarter" },
  { domain: "Purchasing", question: "Which suppliers have the longest lead time over the last 12 months?" },
  { domain: "Operations", question: "Compare open orders against available stock on hand" },
];

type GenieDrawerTab = "instructions" | "questions" | "glossary";

function loadLocalInstructions(): InstructionRule[] {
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

function saveLocalInstructions(items: InstructionRule[]): void {
  if (typeof window === "undefined") return;
  try {
    const localOnly = items.filter((i) => i.source === "local").map(({ id, text }) => ({ id, text }));
    window.localStorage.setItem(GENIE_INSTRUCTIONS_LOCAL_KEY, JSON.stringify(localOnly));
  } catch {
    // ignore storage quota
  }
}

/**
 * Genie Space & Domain Instructions Drawer:
 * 1. Domain Instructions: plain-English business rules persisted via /api/memory (with local fallback)
 * 2. Curated Sample Questions: dynamically drawn from governed measures + domain tiles, 1-click run
 * 3. Trusted Assets & Certified Glossary: searchable certified measures with owner, source, and jump-to-tile
 */
export function GenieSpaceDrawer({
  open,
  onClose,
  list,
  onRunQuestion,
  onJumpToTile,
}: {
  open: boolean;
  onClose: () => void;
  list: InsightList;
  onRunQuestion: (question: string) => void;
  onJumpToTile: (tileId: string) => void;
}) {
  const [mounted, setMounted] = useState(false);
  const [tab, setTab] = useState<GenieDrawerTab>("instructions");
  useEffect(() => setMounted(true), []);
  const [rules, setRules] = useState<InstructionRule[]>([]);
  const [memoryAvailable, setMemoryAvailable] = useState<boolean | null>(null);
  const [loading, setLoading] = useState(false);
  const [draft, setDraft] = useState("");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [glossaryQuery, setGlossaryQuery] = useState("");
  const [questionFilter, setQuestionFilter] = useState("All");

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
    setLoading(true);
    setError(null);
    const local = loadLocalInstructions();
    if (typeof getMemory !== "function") {
      setMemoryAvailable(false);
      setRules(local);
      setLoading(false);
      return;
    }
    getMemory(ctl.signal)
      .then((res) => {
        if (ctl.signal.aborted) return;
        const avail = Boolean(res?.available);
        setMemoryAvailable(avail);
        const serverRules: InstructionRule[] = (res?.items ?? [])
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
        if (!ctl.signal.aborted) setLoading(false);
      });
    return () => ctl.abort();
  }, [open]);

  const measures = list.measures ?? [];
  const activeMonitorsCount = useMemo(
    () => list.items.filter((i) => i.saved && i.schedule).length,
    [list.items],
  );

  const sampleQuestions = useMemo(() => {
    const out: { domain: string; question: string; measureName?: string; tileId?: string }[] = [];
    const seen = new Set<string>();
    for (const m of measures) {
      const q = (m.ask || "").trim();
      if (!q || seen.has(q.toLowerCase())) continue;
      seen.add(q.toLowerCase());
      const tile = list.items.find((it) => it.measure?.id === m.id || it.id === `measure_${m.id}`);
      out.push({ domain: m.owner || "Company", question: q, measureName: m.name, tileId: tile?.id });
    }
    for (const it of list.items) {
      const q = (it.question || "").trim();
      if (!q || seen.has(q.toLowerCase())) continue;
      seen.add(q.toLowerCase());
      out.push({
        domain: it.measure?.owner || (it.group || "Operations").replace(/^Measures:\s*/i, ""),
        question: q,
        measureName: it.title,
        tileId: it.id,
      });
    }
    if (out.length === 0) {
      return [...FALLBACK_SAMPLE_QUESTIONS];
    }
    return out;
  }, [measures, list.items]);

  const questionDomains = useMemo(() => {
    const counts = new Map<string, number>();
    for (const q of sampleQuestions) {
      counts.set(q.domain, (counts.get(q.domain) ?? 0) + 1);
    }
    return ["All", ...[...counts.keys()].sort()];
  }, [sampleQuestions]);

  const shownQuestions = useMemo(
    () =>
      questionFilter === "All"
        ? sampleQuestions
        : sampleQuestions.filter((q) => q.domain === questionFilter),
    [sampleQuestions, questionFilter],
  );

  const filteredGlossary = useMemo(() => {
    const q = glossaryQuery.trim().toLowerCase();
    if (!q) return measures;
    return measures.filter((m) =>
      `${m.name} ${m.definition} ${m.owner} ${m.source} ${(m.dimensions ?? []).join(" ")}`.toLowerCase().includes(q),
    );
  }, [measures, glossaryQuery]);

  if (!open || !mounted) return null;

  const addInstruction = async (rawText: string) => {
    const text = rawText.trim();
    if (!text || saving) return;
    setSaving(true);
    setError(null);
    try {
      if (memoryAvailable && typeof saveMemory === "function") {
        const saved = await saveMemory({ kind: "instruction", text });
        setRules((prev) => [{ id: `mem-${saved.id}`, memoryId: saved.id, text: saved.text, source: "server" }, ...prev]);
      } else {
        const nextItem: InstructionRule = { id: `local-${Date.now()}`, text, source: "local" };
        setRules((prev) => {
          const next = [nextItem, ...prev];
          saveLocalInstructions(next);
          return next;
        });
      }
      setDraft("");
    } catch (err) {
      // Fallback to local rule if memory write is unavailable in current environment
      const nextItem: InstructionRule = { id: `local-${Date.now()}`, text, source: "local" };
      setRules((prev) => {
        const next = [nextItem, ...prev];
        saveLocalInstructions(next);
        return next;
      });
      setDraft("");
      setError(`Saved locally (${plainError(err)})`);
    } finally {
      setSaving(false);
    }
  };

  const removeInstruction = async (rule: InstructionRule) => {
    setError(null);
    if (rule.source === "server" && rule.memoryId !== undefined && typeof forgetMemory === "function") {
      try {
        await forgetMemory(rule.memoryId);
      } catch (err) {
        setError(plainError(err));
        return;
      }
    }
    setRules((prev) => {
      const next = prev.filter((r) => r.id !== rule.id);
      saveLocalInstructions(next);
      return next;
    });
  };

  const findTileForMeasure = (id: string): InsightInfo | undefined =>
    list.items.find((it) => it.measure?.id === id || it.id === `measure_${id}`);

  const drawerTree = (
    <div data-dir="w" className="contents">
      <div
        className="fixed inset-0 z-50 flex justify-end bg-black/50 backdrop-blur-xs"
        role="dialog"
        aria-modal="true"
        aria-label="Workspace guide"
        data-testid="genie-space-drawer"
        onClick={(e) => {
          if (e.target === e.currentTarget) onClose();
        }}
      >
        <div
          style={{ backgroundColor: "var(--bg, #ffffff)" }}
          className="flex h-full w-full max-w-[520px] flex-col border-l border-border-strong bg-bg shadow-2xl"
        >
        {/* Header */}
        <div className="flex items-start justify-between gap-3 border-b border-border px-5 py-4">
          <div className="min-w-0 space-y-0.5">
            <h2 className="flex items-center gap-2 text-[15px] font-semibold tracking-[-0.015em] text-fg">
              <BookOpen className="size-4 shrink-0 text-accent" strokeWidth={2} aria-hidden />
              Workspace guide
            </h2>
            <p className="text-[12px] text-muted">
              Business rules, certified glossary, and curated questions that guide SQL answers.
            </p>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Close workspace guide"
            className="inline-flex size-8 shrink-0 items-center justify-center rounded-lg text-muted hover:bg-hover hover:text-fg cursor-pointer"
          >
            <X className="size-4" strokeWidth={2} aria-hidden />
          </button>
        </div>

        {/* Trusted Assets KPI Strip */}
        <div className="grid grid-cols-3 divide-x divide-border border-b border-border bg-surface/40 px-2 py-2.5 text-center">
          <div className="px-2">
            <div className="text-[16px] font-semibold text-fg tabular-nums" data-testid="genie-space-measures-count">
              {measures.length}
            </div>
            <div className="text-[11px] text-muted">Certified measures</div>
          </div>
          <div className="px-2">
            <div className="text-[16px] font-semibold text-fg tabular-nums" data-testid="genie-space-instructions-count">
              {rules.length}
            </div>
            <div className="text-[11px] text-muted">Domain rules</div>
          </div>
          <div className="px-2">
            <div className="text-[16px] font-semibold text-fg tabular-nums">
              {activeMonitorsCount}
            </div>
            <div className="text-[11px] text-muted">Active alerts</div>
          </div>
        </div>

        {/* Sub-Tabs */}
        <div className="border-b border-border px-5 py-2.5">
          <div role="tablist" aria-label="Workspace guide sections" className="inline-flex w-full items-center gap-1 rounded-lg border border-border bg-surface/50 p-0.5">
            {(
              [
                { id: "instructions", label: "Instructions", count: rules.length },
                { id: "questions", label: "Sample questions", count: sampleQuestions.length },
                { id: "glossary", label: "Trusted glossary", count: measures.length },
              ] as const
            ).map((t) => (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={tab === t.id}
                onClick={() => setTab(t.id)}
                data-testid={`genie-tab-${t.id}`}
                className={cn(
                  "flex-1 whitespace-nowrap rounded-md px-2 py-1.5 text-[11.5px] font-medium transition-colors cursor-pointer",
                  tab === t.id ? "bg-bg text-fg shadow-xs" : "text-muted hover:text-fg",
                )}
              >
                <span>{t.label}</span>
                <span className="ml-1 text-[11px] text-faint tabular-nums">{t.count}</span>
              </button>
            ))}
          </div>
        </div>

        {/* Body */}
        <div className="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          {tab === "instructions" ? (
            <div className="space-y-4" data-testid="genie-instructions-pane">
              <form
                onSubmit={(e) => {
                  e.preventDefault();
                  void addInstruction(draft);
                }}
                className="space-y-2"
              >
                <label className="block text-[12px] font-medium text-fg" htmlFor="genie-instruction-input">
                  Add a domain instruction
                </label>
                <textarea
                  id="genie-instruction-input"
                  rows={2}
                  value={draft}
                  onChange={(e) => setDraft(e.target.value)}
                  placeholder="Fiscal year starts Jan 1; exclude cancelled POs from late counts"
                  data-testid="genie-instruction-input"
                  className="w-full rounded-lg border border-border-strong bg-bg px-3 py-2 text-[12.5px] text-fg outline-none placeholder:text-faint focus:border-accent"
                />
                <div className="flex items-center justify-between gap-2">
                  <span className="text-[11.5px] text-faint">
                    {memoryAvailable ? "Saved to your workspace memory" : "Saved for this workspace"}
                  </span>
                  <button
                    type="submit"
                    disabled={!draft.trim() || saving}
                    data-testid="genie-instruction-submit"
                    className="inline-flex h-7 items-center gap-1 rounded-md bg-fg px-3 text-[12px] font-medium text-bg hover:opacity-90 disabled:opacity-50 cursor-pointer"
                  >
                    {saving ? <Loader2 className="size-3 animate-spin" aria-hidden /> : <Plus className="size-3.5" strokeWidth={2.2} aria-hidden />}
                    Add rule
                  </button>
                </div>
              </form>

              {error && (
                <p className="text-[12px] text-late" role="alert">
                  {error}
                </p>
              )}

              {/* Starter templates */}
              <div className="space-y-1.5">
                <span className="text-[11px] font-semibold uppercase tracking-[0.04em] text-faint">
                  Quick templates
                </span>
                <div className="flex flex-wrap gap-1.5">
                  {STARTER_INSTRUCTIONS.filter((s) => !rules.some((r) => r.text.toLowerCase() === s.toLowerCase())).map((tpl) => (
                    <button
                      key={tpl}
                      type="button"
                      onClick={() => void addInstruction(tpl)}
                      className="rounded-md border border-border/80 bg-surface/50 px-2 py-1 text-left text-[11.5px] text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
                    >
                      + {tpl}
                    </button>
                  ))}
                </div>
              </div>

              {/* Active rules list */}
              <div className="space-y-2 border-t border-border/70 pt-3">
                <div className="text-[12px] font-medium text-fg">Active instructions ({rules.length})</div>
                {loading ? (
                  <p className="text-[12px] text-muted">Loading instructions</p>
                ) : rules.length === 0 ? (
                  <p className="text-[12.5px] text-muted">
                    No domain rules added yet. Add plain-English definitions above so AI SQL follows your fiscal calendar, exclusions, and naming conventions.
                  </p>
                ) : (
                  <ul className="divide-y divide-border/70 border-y border-border/70" data-testid="genie-instructions-list">
                    {rules.map((r) => (
                      <li key={r.id} className="flex items-start justify-between gap-2 py-2.5 text-[12.5px]">
                        <div className="min-w-0 flex-1 space-y-0.5">
                          <p className="text-fg">{r.text}</p>
                          <span className="inline-flex items-center gap-1 text-[11px] text-faint">
                            <Check className="size-3 text-ok" strokeWidth={2.2} aria-hidden />
                            {r.source === "server" ? "Synced to workspace" : "Saved for this workspace"}
                          </span>
                        </div>
                        <button
                          type="button"
                          onClick={() => void removeInstruction(r)}
                          aria-label={`Remove instruction: ${r.text}`}
                          className="inline-flex size-7 shrink-0 items-center justify-center rounded-md text-muted hover:bg-hover hover:text-late cursor-pointer"
                        >
                          <Trash2 className="size-3.5" strokeWidth={2} aria-hidden />
                        </button>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            </div>
          ) : tab === "questions" ? (
            <div className="space-y-3" data-testid="genie-questions-pane">
              <div className="flex flex-wrap items-center gap-1">
                {questionDomains.map((dom) => (
                  <button
                    key={dom}
                    type="button"
                    aria-pressed={questionFilter === dom}
                    onClick={() => setQuestionFilter(dom)}
                    className={cn(
                      "inline-flex h-6 items-center rounded-md px-2 text-[11.5px] font-medium transition-colors cursor-pointer",
                      questionFilter === dom ? "bg-surface-2 text-fg" : "text-muted hover:bg-hover hover:text-fg",
                    )}
                  >
                    {dom}
                  </button>
                ))}
              </div>
              <ul className="space-y-1.5">
                {shownQuestions.map((q, idx) => (
                  <li key={`${q.domain}-${idx}`}>
                    <button
                      type="button"
                      onClick={() => {
                        onRunQuestion(q.question);
                        onClose();
                      }}
                      data-testid={`genie-sample-q-${idx}`}
                      className="flex w-full items-start justify-between gap-2.5 rounded-lg border border-border/80 bg-surface/40 px-3 py-2.5 text-left transition-colors hover:border-border-strong hover:bg-hover cursor-pointer"
                    >
                      <div className="min-w-0 flex-1 space-y-0.5">
                        <div className="flex items-center gap-1.5 text-[11px] text-faint">
                          <Sparkles className="size-3 shrink-0 text-accent" strokeWidth={2} aria-hidden />
                          <span>{q.domain}</span>
                          {q.measureName && <span>· {q.measureName}</span>}
                        </div>
                        <p className="text-[12.5px] font-medium text-fg">{q.question}</p>
                      </div>
                      <ArrowUpRight className="mt-1 size-3.5 shrink-0 text-muted" strokeWidth={2} aria-hidden />
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          ) : (
            <div className="space-y-3" data-testid="genie-glossary-pane">
              <label className="flex h-8 items-center gap-2 rounded-lg border border-border bg-bg px-2.5 text-[12.5px] focus-within:border-border-strong">
                <Search className="size-3.5 shrink-0 text-faint" strokeWidth={2} aria-hidden />
                <input
                  type="search"
                  value={glossaryQuery}
                  onChange={(e) => setGlossaryQuery(e.target.value)}
                  placeholder="Filter certified measures, owners, or source tables"
                  aria-label="Filter certified measures"
                  className="min-w-0 flex-1 bg-transparent text-fg outline-none placeholder:text-faint"
                />
              </label>

              {filteredGlossary.length === 0 ? (
                <p className="py-4 text-center text-[12.5px] text-muted">No certified measure matches that search.</p>
              ) : (
                <ul className="divide-y divide-border/70 border-y border-border/70">
                  {filteredGlossary.map((m) => {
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
                          <span className="inline-flex items-center gap-1 font-mono text-faint">
                            <Database className="size-3 shrink-0" aria-hidden />
                            {m.source}
                          </span>
                          <div className="flex items-center gap-2">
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
                                className="text-fg hover:underline cursor-pointer"
                              >
                                Ask now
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
        </div>
      </div>
      </div>
    </div>
  );

  return createPortal(drawerTree, document.body);
}
