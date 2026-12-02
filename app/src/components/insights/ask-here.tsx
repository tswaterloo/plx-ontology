"use client";

import { ArrowUpRight, Sparkles, X, Zap } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useMemo, useRef } from "react";
import { AnswerCard } from "@/components/answer-card";
import { AskBox } from "@/components/ask-box";
import { AnswerBasis } from "@/components/insights/answer-basis";
import {
  GENIE_MODE_META,
  askRequestExtraForGenieMode,
  type GenieMode,
} from "@/components/insights/genie-one-bar";
import { PinnedHere } from "@/components/insights/pinned";
import { answerToMarkdown, portToAsk } from "@/lib/ask-port";
import { forget, recall, remember } from "@/lib/tab-memory";
import { useThread } from "@/lib/thread";
import type { Answer, MeasureInfo } from "@/lib/types";
import type { Turn } from "@/components/answer-card";

const DRAFT_KEY = "plx.insights.draft";
const LAST_KEY = "plx.insights.last";

const FLASH_FOLLOWUP_CHIPS = [
  "Total CAD vs USD",
  "Top 5 only",
  "Latest month total",
  "Open count only",
] as const;

const CHAT_FOLLOWUP_CHIPS = [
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

const AGENT_WORKFLOW_STAGES = [
  "Plan",
  "Multi-SQL",
  "Reflect",
  "Cited report",
] as const;

interface Last {
  question: string;
  answer: Answer;
}
const isLast = (v: unknown): v is Last =>
  !!v && typeof v === "object" && typeof (v as Last).question === "string" && !!(v as Last).answer && typeof (v as Last).answer === "object" && typeof (v as Last).answer.direct_answer === "string";

/** A question asked on the dashboard itself: multi-turn thread with Flash / Chat / Agent Mode
 * execution, "Answer now" early synthesis in Agent Mode, session instruction propagation,
 * direct chart pinning (`onPinned`), and external sample-question triggers (`queuedPrompt`). */
export function InsightsAsk({
  onPinned,
  queuedPrompt,
  onConsumedPrompt,
  mode = "chat",
  measures = [],
  advanced = false,
  customInstruction = "",
}: {
  onPinned: () => void;
  queuedPrompt?: { id: number; text: string; mode?: GenieMode } | null;
  onConsumedPrompt?: () => void;
  mode?: GenieMode;
  /** The agreed measures (for the answer basis) and whether this reader sees the SQL. */
  measures?: readonly MeasureInfo[];
  advanced?: boolean;
  customInstruction?: string | null;
}) {
  const { turns, run, retry, steer, stop, reset, busy, seed } = useThread("insights");
  const last = turns[turns.length - 1];
  const earlier = turns.slice(0, -1);
  // Coming back shows the last answer (and its chart) again, kept for this tab
  const restored = useRef(false);
  const lastQueuedId = useRef<number | null>(null);

  const modeMeta = GENIE_MODE_META[mode];
  const cleanInstruction = (customInstruction ?? "").trim();

  const spaceOpts = useMemo(
    () => (cleanInstruction ? { focus: cleanInstruction } : undefined),
    [cleanInstruction],
  );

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
    const runMode = queuedPrompt.mode ?? mode;
    void run(
      queuedPrompt.text,
      undefined,
      undefined,
      [],
      askRequestExtraForGenieMode(runMode),
      spaceOpts,
    );
    onConsumedPrompt?.();
  }, [queuedPrompt, mode, run, onConsumedPrompt, spaceOpts]);

  const runFollowUp = (next: string, from: Turn) => {
    const extra = {
      ...(from.request?.extra ?? {}),
      ...askRequestExtraForGenieMode(mode),
    };
    delete extra.clarified;
    void run(next, from.request?.objectId, from.request?.source, [], extra, {
      ...(from.request?.promptPrefix ? { promptPrefix: from.request.promptPrefix } : {}),
      ...(from.request?.spaceLabel ? { spaceLabel: from.request.spaceLabel } : {}),
      ...(spaceOpts ?? {}),
    });
  };

  const handleChip = (chip: string) => {
    if (busy) return;
    const extra = askRequestExtraForGenieMode(mode);
    if (last && last.phase === "done") {
      runFollowUp(chip, last);
    } else {
      void run(chip, undefined, undefined, [], extra, spaceOpts);
    }
  };

  const handleAnswerNow = () => {
    if (!busy) return;
    void steer(
      "Stop further exploration and summarize the findings so far into a concise cited report.",
      undefined,
      undefined,
      [],
      { mode: "fast", deep: false },
      spaceOpts,
    );
  };

  const chips =
    mode === "agent"
      ? AGENT_FOLLOWUP_CHIPS.filter((c) => advanced || !/\bSQL\b/.test(c))
      : mode === "flash"
        ? FLASH_FOLLOWUP_CHIPS
        : CHAT_FOLLOWUP_CHIPS;

  return (
    <section
      className="space-y-3"
      aria-label={mode === "agent" ? "Genie Agent Mode" : mode === "flash" ? "Genie Flash Lookup" : "Ask about your numbers"}
      data-testid="insights-ask"
      data-genie-mode={mode}
    >
      {mode === "agent" && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/80 bg-bg/80 px-3 py-2 text-[12px]"
          data-testid="genie-agent-banner"
        >
          <div className="flex flex-wrap items-center gap-2">
            <span className="inline-flex items-center gap-1.5 font-medium text-fg">
              <Sparkles className="size-3.5 text-accent" strokeWidth={2} aria-hidden />
              Genie Agent Mode
            </span>
            <span className="inline-flex flex-wrap items-center gap-1 text-[11px] text-muted" data-testid="genie-agent-stages">
              {AGENT_WORKFLOW_STAGES.map((stage, idx) => (
                <span key={stage} className="inline-flex items-center gap-1">
                  {idx > 0 && <span className="text-faint">/</span>}
                  <span className="rounded border border-border/70 bg-surface px-1.5 py-0.5 font-medium text-fg">
                    {stage}
                  </span>
                </span>
              ))}
            </span>
          </div>
          <div className="flex items-center gap-2">
            {busy ? (
              <button
                type="button"
                onClick={handleAnswerNow}
                data-testid="genie-agent-answer-now"
                className="inline-flex h-6 items-center gap-1 rounded-md border border-accent bg-accent-soft px-2 text-[11.5px] font-medium text-accent transition-colors hover:bg-hover cursor-pointer"
              >
                <Zap className="size-3 shrink-0" strokeWidth={2} aria-hidden />
                Answer now
              </button>
            ) : (
              <span className="text-muted">Multi-query research with reflection and citations</span>
            )}
          </div>
        </div>
      )}

      {mode === "flash" && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/80 bg-bg/80 px-3 py-1.5 text-[12px]"
          data-testid="genie-flash-banner"
        >
          <span className="inline-flex items-center gap-1.5 font-medium text-fg">
            <Zap className="size-3.5 text-accent" strokeWidth={2} aria-hidden />
            Flash Mode
          </span>
          <span className="text-muted">Fast 1-shot lookup with concise output and minimal latency</span>
        </div>
      )}

      {cleanInstruction && (
        <div
          data-testid="insights-ask-session-rule"
          className="flex flex-wrap items-center gap-1.5 rounded-md border border-accent/35 bg-accent-soft px-2.5 py-1 text-[11.5px] text-fg"
        >
          <span className="font-semibold text-accent">Active session rule:</span>
          <span className="min-w-0 flex-1 truncate">{cleanInstruction}</span>
        </div>
      )}

      <AskBox
        size="sm"
        draftKey={DRAFT_KEY}
        label={modeMeta.inputLabel}
        placeholder={modeMeta.placeholder}
        onSubmit={(question, pins) => {
          const extra = askRequestExtraForGenieMode(mode);
          if (last && last.phase === "done" && pins.length === 0) {
            runFollowUp(question, last);
          } else {
            void run(question, pins[0]?.object_id, undefined, [], extra, spaceOpts);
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
              href={`/ask?port=1&mode=${encodeURIComponent(mode)}`}
              prefetch={false}
              data-testid="insights-ask-open-ask"
              onClick={() =>
                portToAsk({
                  kind: "insight",
                  title: last.question,
                  subtitle: `Continued from charts (${modeMeta.label})`,
                  backHref: "/insights",
                  backLabel: "Charts",
                  sql: last.answer?.charts?.[0]?.sql ?? last.answer?.cited?.[0]?.query ?? undefined,
                  summaryMarkdown: last.answer ? answerToMarkdown(last.answer, last.question) : undefined,
                  metadata: [
                    { label: "Genie mode", value: modeMeta.label },
                    ...(cleanInstruction ? [{ label: "Session rule", value: cleanInstruction }] : []),
                  ],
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
            {last.phase === "done" && last.answer && (
              <AnswerBasis answer={last.answer} question={last.question} measures={measures} advanced={advanced} />
            )}
            <AnswerCard turn={last} onRetry={() => retry(last)} onAsk={busy ? undefined : (next) => runFollowUp(next, last)} />
          </PinnedHere.Provider>
        </div>
      )}
    </section>
  );
}
