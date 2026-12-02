"use client";

import { ArrowUpRight, X } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useMemo, useRef } from "react";
import { AnswerCard } from "@/components/answer-card";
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

const LAST_KEY = "plx.insights.last";

interface Last {
  question: string;
  answer: Answer;
}
const isLast = (v: unknown): v is Last =>
  !!v && typeof v === "object" && typeof (v as Last).question === "string" && !!(v as Last).answer && typeof (v as Last).answer === "object" && typeof (v as Last).answer.direct_answer === "string";

/** The answers to the Insights box (owner 12-02: one way to ask). The box above sends each
 * question here (`queuedPrompt`): the first starts the conversation, the next ones continue it
 * while it is open; Close starts a new one. Deep (agent mode) can be told to answer early. The
 * answer's own follow-up questions, the chart pin (`onPinned`) and Open in Ask are under it. */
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
    if (last && last.phase === "done") runFollowUp(queuedPrompt.text, last, runMode);
    else void run(queuedPrompt.text, undefined, undefined, [], askRequestExtraForGenieMode(runMode), spaceOpts);
    onConsumedPrompt?.();
  }, [queuedPrompt]); // eslint-disable-line react-hooks/exhaustive-deps

  function runFollowUp(next: string, from: Turn, runMode: GenieMode = mode) {
    const extra = {
      ...(from.request?.extra ?? {}),
      ...askRequestExtraForGenieMode(runMode),
    };
    delete extra.clarified;
    void run(next, from.request?.objectId, from.request?.source, [], extra, {
      ...(from.request?.promptPrefix ? { promptPrefix: from.request.promptPrefix } : {}),
      ...(from.request?.spaceLabel ? { spaceLabel: from.request.spaceLabel } : {}),
      ...(spaceOpts ?? {}),
    });
  }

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

  return (
    <section
      className="space-y-3"
      aria-label="Answers to your questions"
      data-testid="insights-ask"
      data-genie-mode={mode}
    >
      {busy && (
        <div
          className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-border/80 bg-bg/80 px-3 py-2 text-[12px]"
          data-testid="genie-agent-banner"
        >
          <span className="text-muted">{mode === "agent" ? "Deep is working through the question in steps." : "Reading the data for your question."}</span>
          <span className="flex items-center gap-1.5">
            {mode === "agent" && (
              <button
                type="button"
                onClick={handleAnswerNow}
                title="Stop looking further and answer now with what it has found"
                data-testid="genie-agent-answer-now"
                className="inline-flex h-6 items-center rounded-md border border-accent bg-accent-soft px-2 text-[11.5px] font-medium text-accent transition-colors hover:bg-hover cursor-pointer"
              >
                Answer now
              </button>
            )}
            <button
              type="button"
              onClick={stop}
              title="Stop this question"
              data-testid="insights-ask-stop"
              className="inline-flex h-6 items-center rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-muted transition-colors hover:border-border-strong hover:text-fg cursor-pointer"
            >
              Stop
            </button>
          </span>
        </div>
      )}

      {cleanInstruction && (
        <div
          data-testid="insights-ask-session-rule"
          className="flex flex-wrap items-center gap-1.5 rounded-md border border-accent/35 bg-accent-soft px-2.5 py-1 text-[11.5px] text-fg"
        >
          <span className="font-semibold text-accent">Answers follow your instruction:</span>
          <span className="min-w-0 flex-1 truncate">{cleanInstruction}</span>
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
                    { label: "Mode", value: modeMeta.label },
                    ...(cleanInstruction ? [{ label: "Session rule", value: cleanInstruction }] : []),
                  ],
                  suggestedPrompts: [
                    "Break down the main drivers here",
                    "Check underlying records behind these numbers",
                  ],
                })
              }
              title="Continue this conversation on the Ask page, with its sources"
              className="liquid-glass-surface inline-flex h-7 items-center gap-1 rounded-md border border-border/70 px-2 text-[12px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover"
            >
              <span>Open in Ask</span>
              <ArrowUpRight className="size-3.5 text-muted" aria-hidden />
            </Link>
            <button type="button" onClick={() => {
                forget(LAST_KEY);
                reset();
              }} aria-label="Close this answer" title="Close this conversation; the next question starts a new one" className="inline-flex h-7 items-center gap-1 rounded-md px-2 text-[12px] font-medium hover:bg-hover cursor-pointer">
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
