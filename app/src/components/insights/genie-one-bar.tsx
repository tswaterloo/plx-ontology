"use client";

import { ArrowUpRight, BookOpen, Check, Search, Sparkles, TrendingUp } from "@/lib/icons";
import { useMemo, useState } from "react";
import { cn } from "@/lib/cn";
import type { InsightList } from "@/lib/types";

type MeasureItem = NonNullable<InsightList["measures"]>[number];

export type GenieMode = "ask" | "agent";

export interface GenieOneBarProps {
  mode: GenieMode;
  onModeChange: (mode: GenieMode) => void;
  onSubmitPrompt: (prompt: string, mode: GenieMode) => void;
  onOpenGuide: () => void;
  measures?: MeasureItem[];
  verifiedCount?: number;
}

/**
 * Unified Genie One Command Strip at the top of /insights.
 * Surfaces natural-language Q&A, Deep Research Agent Mode, and 1-click smart metric/driver chips
 * without cluttering the dashboard canvas.
 */
export function GenieOneBar({
  mode,
  onModeChange,
  onSubmitPrompt,
  onOpenGuide,
  measures = [],
  verifiedCount = 0,
}: GenieOneBarProps) {
  const [draft, setDraft] = useState("");

  const topMeasureName = measures[0]?.name ?? "revenue";
  const secondMeasureName = measures[1]?.name ?? "late POs";

  const smartChips = useMemo(() => {
    if (mode === "agent") {
      return [
        `Why did ${topMeasureName} change?`,
        `Forecast ${topMeasureName} next 3 months`,
        `Find anomalies in ${topMeasureName}`,
        `Break down ${secondMeasureName} by driver`,
      ];
    }
    const measureChips = measures
      .slice(0, 3)
      .map((m) => `Show ${m.name} by month`);
    const fallbacks = [
      "Show monthly revenue invoiced",
      "Top 10 customers by open orders",
      "Late POs by supplier",
    ];
    const combined = [...measureChips, ...fallbacks];
    return Array.from(new Set(combined)).slice(0, 4);
  }, [mode, measures, topMeasureName, secondMeasureName]);

  const submit = (text?: string) => {
    const query = (text ?? draft).trim();
    if (!query) return;
    onSubmitPrompt(query, mode);
    if (!text) setDraft("");
  };

  return (
    <section
      aria-label="Genie One command strip"
      data-testid="genie-one-command-strip"
      className="rounded-xl border border-border/80 bg-surface/75 px-3.5 py-3 shadow-xs backdrop-blur-sm"
    >
      <div className="flex flex-wrap items-center gap-2">
        {/* Mode switcher: Ask Genie vs Deep Research Agent */}
        <div
          role="radiogroup"
          aria-label="Genie mode"
          className="inline-flex shrink-0 items-center gap-0.5 rounded-lg border border-border bg-bg p-0.5"
        >
          <button
            type="button"
            role="radio"
            aria-checked={mode === "ask"}
            onClick={() => onModeChange("ask")}
            data-testid="genie-mode-ask"
            className={cn(
              "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
              mode === "ask"
                ? "bg-fg text-bg shadow-2xs"
                : "text-muted hover:text-fg",
            )}
          >
            <Sparkles className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            Ask Genie
          </button>
          <button
            type="button"
            role="radio"
            aria-checked={mode === "agent"}
            onClick={() => onModeChange("agent")}
            data-testid="genie-mode-agent"
            className={cn(
              "inline-flex h-7 items-center gap-1.5 rounded-md px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
              mode === "agent"
                ? "bg-fg text-bg shadow-2xs"
                : "text-muted hover:text-fg",
            )}
          >
            <TrendingUp className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
            Deep Research Agent
          </button>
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
              aria-label={mode === "agent" ? "Run Deep Research Agent question" : "Ask Genie a question"}
              placeholder={
                mode === "agent"
                  ? "Ask Genie Agent to decompose drivers, detect anomalies, or forecast a metric..."
                  : "Ask Genie about any number, trend, or verified measure..."
              }
              className="h-8 w-full rounded-lg border border-border bg-bg pr-3 pl-8 text-[13px] text-fg placeholder:text-faint focus:border-accent focus:outline-none"
            />
          </div>
          <button
            type="submit"
            disabled={!draft.trim()}
            data-testid="genie-one-submit"
            className="inline-flex h-8 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-3 text-[12px] font-medium text-bg transition-opacity hover:opacity-90 disabled:cursor-default disabled:opacity-45 cursor-pointer"
          >
            <span>{mode === "agent" ? "Run Agent" : "Ask Genie"}</span>
            <ArrowUpRight className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
          </button>
        </form>

        {/* Verified measures indicator + Guide shortcut */}
        <div className="hidden items-center gap-2 xl:flex">
          {verifiedCount > 0 && (
            <span
              data-testid="genie-verified-count"
              className="inline-flex h-7 items-center gap-1 rounded-md border border-ok/25 bg-ok/10 px-2 text-[11.5px] font-medium text-ok"
            >
              <Check className="size-3 shrink-0" strokeWidth={2.3} aria-hidden />
              <span className="num">{verifiedCount}</span> verified
            </span>
          )}
          <button
            type="button"
            onClick={onOpenGuide}
            data-testid="genie-one-guide-btn"
            className="inline-flex h-7 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
          >
            <BookOpen className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            Space Guide
          </button>
        </div>
      </div>

      {/* Smart metric / driver chips */}
      <div
        className="mt-2.5 flex flex-wrap items-center gap-1.5"
        role="group"
        aria-label={mode === "agent" ? "Deep Research Agent prompts" : "Smart metric prompts"}
        data-testid="genie-one-chips"
      >
        <span className="text-[11px] font-medium text-faint">
          {mode === "agent" ? "Agent playbooks:" : "Try asking:"}
        </span>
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
    </section>
  );
}
