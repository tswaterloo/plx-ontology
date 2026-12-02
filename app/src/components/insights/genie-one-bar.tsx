"use client";

import { ArrowUpRight, BookOpen, MessageSquare, Search, Sparkles, Zap } from "@/lib/icons";
import { useEffect, useMemo, useState } from "react";
import { cn } from "@/lib/cn";
import type { AskRunExtra } from "@/lib/thread";
import { SAMPLE_GROUPS, firstGroup, type SampleGroup } from "@/components/insights/sample-questions";
import type { InsightList } from "@/lib/types";

type MeasureItem = NonNullable<InsightList["measures"]>[number];

export type GenieMode = "flash" | "chat" | "agent";

export const GENIE_MODE_STORAGE_KEY = "plx.genie.mode.v1";

export interface GenieModeMeta {
  id: GenieMode;
  label: string;
  speedTag: string;
  tradeoffHint: string;
  hoverDetail: string;
  submitLabel: string;
  inputLabel: string;
  placeholder: string;
  chipsLabel: string;
  apiMode: NonNullable<AskRunExtra["mode"]>;
  deep: boolean;
}

export const GENIE_MODE_ORDER: readonly GenieMode[] = ["flash", "chat", "agent"] as const;

export const GENIE_MODE_META: Record<GenieMode, GenieModeMeta> = {
  flash: {
    id: "flash",
    label: "Flash",
    speedTag: "Fastest · 1-shot",
    tradeoffHint: "Use Flash when you want one number fast, like a total or a count.",
    hoverDetail: "Flash: fast concise 1-shot lookup with minimal latency.",
    submitLabel: "Flash Lookup",
    inputLabel: "Run a Flash lookup question",
    placeholder: "Quick lookup: ask for a single figure, total, or current count...",
    chipsLabel: "Quick lookups:",
    apiMode: "fast",
    deep: false,
  },
  chat: {
    id: "chat",
    label: "Chat",
    speedTag: "Balanced · SQL + chart",
    tradeoffHint: "Use Chat for most questions: you get the answer, a chart and how it was calculated.",
    hoverDetail: "Chat: single SQL query, auto-chart, and glass-box trace.",
    submitLabel: "Ask Genie",
    inputLabel: "Ask Genie in Chat mode",
    placeholder: "Ask Genie about any number, trend, or measure",
    chipsLabel: "Try asking:",
    apiMode: "auto",
    deep: false,
  },
  agent: {
    id: "agent",
    label: "Agent Mode",
    speedTag: "Deepest · Multi-SQL report",
    tradeoffHint: "Use Agent for why or what-next questions: it looks at the numbers several ways and writes a short report. It takes longer.",
    hoverDetail: "Agent Mode: multi-step research plan, multiple SQL queries, reflection, and cited report.",
    submitLabel: "Run Agent",
    inputLabel: "Run Genie Agent Mode research question",
    placeholder: "Investigate why a metric shifted, decompose drivers, or forecast next quarter...",
    chipsLabel: "Agent playbooks:",
    apiMode: "deep",
    deep: true,
  },
};

export function normalizeGenieMode(raw: unknown): GenieMode {
  if (raw === "flash" || raw === "chat" || raw === "agent") return raw;
  if (raw === "ask") return "chat";
  return "chat";
}

export function loadGenieMode(): GenieMode {
  if (typeof window === "undefined") return "chat";
  try {
    return normalizeGenieMode(window.localStorage.getItem(GENIE_MODE_STORAGE_KEY));
  } catch {
    return "chat";
  }
}

export function saveGenieMode(mode: GenieMode): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(GENIE_MODE_STORAGE_KEY, mode);
  } catch {
    // ignore storage quota errors
  }
}

export function askRequestExtraForGenieMode(mode: GenieMode): Pick<AskRunExtra, "mode" | "deep"> {
  const meta = GENIE_MODE_META[mode];
  return { mode: meta.apiMode, deep: meta.deep };
}

export interface GenieOneBarProps {
  mode: GenieMode;
  onModeChange: (mode: GenieMode) => void;
  onSubmitPrompt: (prompt: string, mode: GenieMode) => void;
  onOpenGuide: () => void;
  onToggleDecisionBot?: () => void;
  decisionBotOpen?: boolean;
  measures?: MeasureItem[];
  sessionInstruction?: string;
  /** The reader's work roles and owner flag (Me): which team's sample questions show first. */
  roles?: readonly string[];
  owner?: boolean;
}

// set once the person has asked here (this browser): the one-line intro is for the first visit
const ASKED_KEY = "plx.insights.asked";
function askedBefore(): boolean {
  try {
    return localStorage.getItem(ASKED_KEY) === "1";
  } catch {
    return false; // storage off: the intro line shows, nothing else changes
  }
}
function markAsked(): void {
  try {
    localStorage.setItem(ASKED_KEY, "1");
  } catch {
    // storage off: the intro shows again next visit
  }
}

/**
 * Unified Genie One Command Strip at the top of the analytics canvas.
 * Exposes Databricks Genie Agents' 3 execution modes (Flash, Chat, Agent Mode),
 * smart metric prompts, Decision Bot shortcut, and Knowledge Store drawer trigger.
 */
export function GenieOneBar({
  mode,
  onModeChange,
  onSubmitPrompt,
  onOpenGuide,
  onToggleDecisionBot,
  decisionBotOpen = false,
  measures = [],
  sessionInstruction = "",
  roles,
  owner,
}: GenieOneBarProps) {
  const [draft, setDraft] = useState("");
  const [group, setGroup] = useState<SampleGroup>(() => firstGroup(roles, owner));
  const [asked, setAsked] = useState(false);
  useEffect(() => setAsked(askedBefore()), []);
  useEffect(() => setGroup(firstGroup(roles, owner)), [roles, owner]);
  const activeMeta = GENIE_MODE_META[mode];

  const topMeasureName = measures[0]?.name ?? "revenue";
  const secondMeasureName = measures[1]?.name ?? "late POs";

  const smartChips = useMemo(() => {
    if (mode === "flash") {
      return [
        `Current ${topMeasureName} total`,
        `Count of open ${secondMeasureName}`,
        "Today's open sales orders by currency",
        "Overdue receivables total right now",
      ];
    }
    if (mode === "agent") {
      return [
        `Why did ${topMeasureName} change?`,
        `Forecast ${topMeasureName} next 3 months`,
        `Find anomalies in ${topMeasureName}`,
        `Break down ${secondMeasureName} by driver`,
      ];
    }
    return [];
  }, [mode, topMeasureName, secondMeasureName]);

  const submit = (text?: string) => {
    const query = (text ?? draft).trim();
    if (!query) return;
    onSubmitPrompt(query, mode);
    if (!asked) {
      markAsked();
      setAsked(true);
    }
    if (!text) setDraft("");
  };

  const hasSessionRule = sessionInstruction.trim().length > 0;

  return (
    <section
      aria-label="Genie One command strip"
      data-testid="genie-one-command-strip"
      className="rounded-xl border border-border/80 bg-surface/75 px-3.5 py-3 shadow-xs backdrop-blur-sm"
    >
      {!asked && (
        <p className="mb-2.5 text-[13.5px] leading-5 text-fg" data-testid="insights-intro">
          Ask about sales, orders, purchasing or quality in your own words. Each answer shows a chart, the table behind it and how it was calculated.
        </p>
      )}
      <div className="flex flex-wrap items-center gap-2">
        {/* 3-Mode Genie Agent Selector: Flash | Chat | Agent Mode */}
        <div
          role="radiogroup"
          aria-label="Genie execution mode"
          data-testid="genie-mode-selector"
          className="inline-flex shrink-0 items-center gap-0.5 rounded-lg border border-border bg-bg p-0.5"
        >
          {GENIE_MODE_ORDER.map((modeId) => {
            const meta = GENIE_MODE_META[modeId];
            const selected = mode === modeId;
            return (
              <button
                key={modeId}
                type="button"
                role="radio"
                aria-checked={selected}
                title={meta.hoverDetail}
                onClick={() => onModeChange(modeId)}
                data-testid={`genie-mode-${modeId}`}
                className={cn(
                  "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
                  selected
                    ? "bg-fg text-bg shadow-2xs"
                    : "text-muted hover:text-fg",
                )}
              >
                {modeId === "flash" ? (
                  <Zap className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                ) : modeId === "chat" ? (
                  <MessageSquare className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                ) : (
                  <Sparkles className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
                )}
                <span>{meta.label}</span>
              </button>
            );
          })}
        </div>

        {/* Natural-language question input */}
        <form
          className="flex min-w-[240px] flex-1 items-center gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            submit();
          }}
        >
          <div className="relative flex-1">
            <Search
              className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-faint"
              strokeWidth={2}
              aria-hidden
            />
            <input
              type="text"
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              data-testid="genie-one-input"
              aria-label={activeMeta.inputLabel}
              placeholder={activeMeta.placeholder}
              className="h-8 w-full rounded-lg border border-border bg-bg pr-3 pl-8 text-[13px] text-fg placeholder:text-faint focus:border-accent focus:outline-none"
            />
          </div>
          <button
            type="submit"
            disabled={!draft.trim()}
            data-testid="genie-one-submit"
            className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-3 text-[12px] font-medium text-bg transition-opacity hover:opacity-90 disabled:cursor-default disabled:opacity-45 cursor-pointer"
          >
            <span>{activeMeta.submitLabel}</span>
            <ArrowUpRight className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
          </button>
        </form>

        {/* Decision Bot + Knowledge Store shortcut */}
        <div className="flex items-center gap-1.5">
          {onToggleDecisionBot && (
            <button
              type="button"
              aria-expanded={decisionBotOpen}
              onClick={onToggleDecisionBot}
              title="Say or type a decision you are weighing; it reads the numbers and can start the follow-up work, which you confirm"
              data-testid="genie-one-decision-bot-btn"
              className={cn(
                "inline-flex h-7 items-center gap-1 rounded-md border px-2 text-[11.5px] font-medium transition-colors cursor-pointer",
                decisionBotOpen
                  ? "border-accent bg-accent-soft text-accent"
                  : "border-border bg-bg text-fg hover:border-border-strong hover:bg-hover",
              )}
            >
              <Zap className="size-3 shrink-0" strokeWidth={2} aria-hidden />
              Decision Bot
            </button>
          )}
          <button
            type="button"
            onClick={onOpenGuide}
            title="What the box knows: each number's definition, the instructions it follows, a glossary and sample questions"
            data-testid="genie-one-guide-btn"
            className={cn(
              "inline-flex h-7 items-center gap-1 rounded-md border px-2 text-[11.5px] font-medium transition-colors cursor-pointer",
              hasSessionRule
                ? "border-accent/50 bg-accent-soft text-accent hover:border-accent"
                : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
            )}
          >
            <BookOpen className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            <span>Knowledge Store</span>
            {hasSessionRule && (
              <span
                data-testid="genie-session-rule-badge"
                className="ml-0.5 rounded bg-bg px-1 py-0.5 text-[10px] font-semibold text-accent"
              >
                Rule on
              </span>
            )}
          </button>
        </div>
      </div>

      {/* One plain line on when to use the chosen mode */}
      <p data-testid="genie-mode-hint" className="mt-2.5 text-[12px] leading-5 text-muted">
        <span className="mr-1.5 rounded border border-border/80 bg-bg px-1.5 py-0.5 font-medium text-fg">{activeMeta.label}</span>
        {activeMeta.tradeoffHint}
      </p>

      {mode === "chat" ? (
        <div className="mt-2.5 space-y-2 border-t border-border/50 pt-2" data-testid="insights-samples">
          <div role="tablist" aria-label="Sample questions by team" className="flex flex-wrap items-center gap-1">
            <span className="mr-1 text-[11.5px] font-medium text-faint">Questions people ask:</span>
            {SAMPLE_GROUPS.map((g) => (
              <button
                key={g.id}
                type="button"
                role="tab"
                aria-selected={g.id === group.id}
                onClick={() => setGroup(g)}
                data-testid={`samples-${g.id}`}
                className={cn(
                  "inline-flex h-6 items-center rounded-md px-2 text-[11.5px] font-medium transition-colors cursor-pointer",
                  g.id === group.id ? "bg-surface-2 text-fg" : "text-muted hover:bg-hover hover:text-fg",
                )}
              >
                {g.label}
              </button>
            ))}
          </div>
          <div className="flex flex-wrap gap-1.5" role="group" aria-label={`${group.label} questions`} data-testid="genie-one-chips">
            {group.questions.map((q) => (
              <button
                key={q}
                type="button"
                onClick={() => submit(q)}
                className="inline-flex min-h-7 items-center rounded-md border border-border/80 bg-bg px-2.5 py-1 text-left text-[12.5px] text-fg/85 transition-colors hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
              >
                {q}
              </button>
            ))}
          </div>
        </div>
      ) : (
        <div
          className="mt-2.5 flex flex-wrap items-center gap-1.5 border-t border-border/50 pt-2"
          role="group"
          aria-label={mode === "agent" ? "Genie Agent Mode prompts" : "Flash lookup prompts"}
          data-testid="genie-one-chips"
        >
          <span className="text-[11px] font-medium text-faint">{activeMeta.chipsLabel}</span>
          {smartChips.map((chip) => (
            <button
              key={chip}
              type="button"
              onClick={() => submit(chip)}
              className="inline-flex h-6 items-center rounded-md border border-border/80 bg-bg px-2 text-[11.5px] text-muted transition-colors hover:border-border-strong hover:bg-hover hover:text-fg cursor-pointer"
            >
              {chip}
            </button>
          ))}
        </div>
      )}
    </section>
  );
}
