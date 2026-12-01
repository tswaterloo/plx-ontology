"use client";

import { ArrowUpRight, Sparkles, X } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useRef } from "react";
import { AnswerCard } from "@/components/answer-card";
import { AskBox } from "@/components/ask-box";
import { PinnedHere } from "@/components/insights/pinned";
import { answerToMarkdown, portToAsk } from "@/lib/ask-port";
import { forget, recall, remember } from "@/lib/tab-memory";
import { useThread } from "@/lib/thread";
import type { Answer } from "@/lib/types";

const DRAFT_KEY = "plx.insights.draft";
const LAST_KEY = "plx.insights.last";

const ASK_FOLLOWUP_CHIPS = [
  "Break down by supplier",
  "Last 90 days",
  "Compare vs prior period",
  "Top 10 only",
  "Why did this change?",
  "Forecast next 3 months",
] as const;

const AGENT_FOLLOWUP_CHIPS = [
  "Decompose root-cause drivers",
  "Forecast next 3 months",
  "Detect statistical anomalies",
  "Compare vs prior period",
  "Break down by customer",
  "Show SQL & source lineage",
] as const;

interface Last {
  question: string;
  answer: Answer;
}
const isLast = (v: unknown): v is Last =>
  !!v && typeof v === "object" && typeof (v as Last).question === "string" && !!(v as Last).answer && typeof (v as Last).answer === "object" && typeof (v as Last).answer.direct_answer === "string";

/** A question asked on the dashboard itself: multi-turn thread with quick refinement chips,
 * direct chart pinning (`onPinned`), and external sample-question triggers (`queuedPrompt`). */
export function InsightsAsk({
  onPinned,
  queuedPrompt,
  onConsumedPrompt,
  mode = "ask",
}: {
  onPinned: () => void;
  queuedPrompt?: { id: number; text: string } | null;
  onConsumedPrompt?: () => void;
  mode?: "ask" | "agent";
}) {
  const { turns, run, retry, followUp, stop, reset, busy, seed } = useThread("insights");
  const last = turns[turns.length - 1];
  const earlier = turns.slice(0, -1);
  // Coming back shows the last answer (and its chart) again, kept for this tab
  const restored = useRef(false);
  const lastQueuedId = useRef<number | null>(null);
  useEffect(() => {
    const kept = recall(LAST_KEY, isLast);
    if (kept) seed([{ question: kept.question, answer: kept.answer }]);
    restored.current = true;
  }, [seed]);
  useEffect(() => {
    if (!restored.current) return;
    if (last && last.phase === "done" && last.answer) remember(LAST_KEY, { question: last.question, answer: last.answer });
  }, [last]);
  useEffect(() => {
    if (!queuedPrompt || queuedPrompt.id === lastQueuedId.current) return;
    lastQueuedId.current = queuedPrompt.id;
    run(queuedPrompt.text);
    onConsumedPrompt?.();
  }, [queuedPrompt, run, onConsumedPrompt]);

  const handleChip = (chip: string) => {
    if (busy) return;
    if (last && last.phase === "done") {
      followUp(chip, last);
    } else {
      run(chip);
    }
  };

  const chips = mode === "agent" ? AGENT_FOLLOWUP_CHIPS : ASK_FOLLOWUP_CHIPS;

  return (
    <section className="space-y-3" aria-label={mode === "agent" ? "Genie Deep Research Agent" : "Ask about your numbers"} data-testid="insights-ask">
      {mode === "agent" && (
        <div className="flex flex-wrap items-center justify-between gap-2 text-[12px]" data-testid="genie-agent-banner">
          <span className="inline-flex items-center gap-1.5 font-medium text-fg">
            <Sparkles className="size-3.5 text-accent" strokeWidth={2} aria-hidden />
            Genie Deep Research Agent
          </span>
          <span className="text-muted">Multi-step driver analysis, anomaly detection, and 3-month forecasting over verified SQL</span>
        </div>
      )}
      <AskBox
        size="sm"
        draftKey={DRAFT_KEY}
        label={mode === "agent" ? "Genie Deep Research Agent" : "Ask about your numbers"}
        placeholder={
          mode === "agent"
            ? "Ask Genie Agent to investigate a metric change, detect anomalies, or forecast next quarter"
            : "Ask about a number or ask for a chart; add it to your charts from the answer"
        }
        onSubmit={(question, pins) => {
          if (last && last.phase === "done" && pins.length === 0) {
            followUp(question, last);
          } else {
            run(question, pins[0]?.object_id);
          }
        }}
        busy={busy}
        onStop={stop}
      />

      {/* Context-aware multi-turn refinement chips (shown only once there is an active answer to refine) */}
      {last && (
        <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Quick follow-up prompts">
          <span className="inline-flex items-center gap-1 text-[11.5px] text-faint">
            <Sparkles className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            {mode === "agent" ? "Next step:" : "Refine:"}
          </span>
          {chips.map((chip) => (
            <button
              key={chip}
              type="button"
              disabled={busy}
              onClick={() => handleChip(chip)}
              className="inline-flex h-6 items-center rounded-md border border-border/80 bg-bg px-2 text-[11.5px] text-muted transition-colors hover:border-border-strong hover:bg-hover hover:text-fg disabled:opacity-50 cursor-pointer"
            >
              {chip}
            </button>
          ))}
        </div>
      )}

      {earlier.length > 0 && (
        <div className="space-y-1 border-t border-border/70 pt-2 text-[12px] text-muted" data-testid="insights-ask-history">
          {earlier.map((t, i) => (
            <div key={t.id ?? i} className="truncate">
              <span className="font-medium text-fg">Turn {i + 1}:</span> {t.question}
            </div>
          ))}
        </div>
      )}

      {last && (
        <div className="space-y-2 border-t border-border pt-3" data-testid="insights-ask-answer">
          <div className="flex items-baseline gap-2">
            <h2 className="flex-1 text-[14px] font-semibold break-words">{last.question}</h2>
            <Link
              href="/ask?port=1"
              prefetch={false}
              data-testid="insights-ask-open-ask"
              onClick={() =>
                portToAsk({
                  kind: "insight",
                  title: last.question,
                  subtitle: "Continued from charts",
                  backHref: "/insights",
                  backLabel: "Charts",
                  sql: last.answer?.charts?.[0]?.sql ?? last.answer?.cited?.[0]?.query ?? undefined,
                  summaryMarkdown: last.answer ? answerToMarkdown(last.answer, last.question) : undefined,
                  suggestedPrompts: [
                    "Break down the main drivers here",
                    "Check underlying records behind these numbers",
                  ],
                })
              }
              className="liquid-glass-surface inline-flex h-7 items-center gap-1 rounded-md border border-border/70 px-2 text-[12px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover"
            >
              <span>Open in Ask</span>
              <ArrowUpRight className="size-3.5 text-muted" aria-hidden />
            </Link>
            <button type="button" onClick={() => {
                forget(LAST_KEY);
                reset();
              }} aria-label="Close this answer" className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[12px] font-medium hover:bg-hover cursor-pointer">
              <X className="size-3.5" aria-hidden /> Close
            </button>
          </div>
          <PinnedHere.Provider value={onPinned}>
            <AnswerCard turn={last} onRetry={() => retry(last)} onAsk={busy ? undefined : (next) => followUp(next, last)} />
          </PinnedHere.Provider>
        </div>
      )}
    </section>
  );
}
