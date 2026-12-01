"use client";

import { ArrowUpRight, Loader2, Send, Sparkles, Square, X } from "@/lib/icons";
import Link from "next/link";
import { useEffect, useMemo, useRef, useState } from "react";
import { AnswerCard } from "@/components/answer-card";
import { PinnedHere } from "@/components/insights/pinned";
import { cn } from "@/lib/cn";
import { insightTilePortPayload, portToAsk } from "@/lib/ask-port";
import { useThread } from "@/lib/thread";
import type { InsightInfo, InsightResult } from "@/lib/types";

/** Pure: build context-aware refinement chips from a tile's real columns, measure, and domain. */
export function buildFollowUpChips(
  item: InsightInfo,
  data?: InsightResult | null,
  dimensions?: readonly string[],
  opts?: { hideWhyChip?: boolean },
): string[] {
  const chips: string[] = [];
  const lower = `${item.title} ${item.group} ${item.measure?.owner ?? ""} ${(data?.columns ?? []).join(" ")}`.toLowerCase();
  const preferredDim = (dimensions ?? []).find((d) => !/month|date|period/i.test(d));
  if (preferredDim) {
    chips.push(`Break down by ${preferredDim.replace(/_/g, " ")}`);
  } else if (/purchas|po|supplier|payable/.test(lower)) {
    chips.push("Break down by supplier");
  } else if (/sale|order|customer|revenue|receiv/.test(lower)) {
    chips.push("Break down by customer");
  } else if (/batch|stock|product|quality|hold/.test(lower)) {
    chips.push("Break down by product");
  } else {
    chips.push("Break down by supplier");
  }
  chips.push("Last 90 days", "Compare vs prior period", "Top 10 only");
  if (!opts?.hideWhyChip) {
    chips.push("Why did this change?");
  }
  return chips;
}

/**
 * Databricks Genie-style conversational multi-turn refinement bar inside an expanded tile.
 * Runs live follow-up queries in place without leaving the dashboard and lets operators pin
 * any refined chart directly back onto the canvas.
 */
export function TileFollowUpBar({
  item,
  data,
  dimensions,
  onPinned,
  externalPrompt,
  onConsumedExternal,
  hideWhyChip = false,
}: {
  item: InsightInfo;
  data: InsightResult;
  dimensions?: readonly string[];
  onPinned?: () => void;
  externalPrompt?: string | null;
  onConsumedExternal?: () => void;
  hideWhyChip?: boolean;
}) {
  const { turns, run, retry, followUp, stop, reset, busy } = useThread(`tile:${item.id}`);
  const [draft, setDraft] = useState("");
  const lastExternalRef = useRef<string | null>(null);
  const chips = useMemo(
    () => buildFollowUpChips(item, data, dimensions, { hideWhyChip }),
    [item, data, dimensions, hideWhyChip],
  );

  const submitPrompt = (rawText: string) => {
    const text = rawText.trim();
    if (!text || busy) return;
    setDraft("");
    const last = turns[turns.length - 1];
    if (last && last.phase === "done") {
      followUp(text, last);
    } else {
      const contextual = `For the chart "${item.title}": ${text}`;
      run(contextual);
    }
  };

  useEffect(() => {
    if (externalPrompt && externalPrompt !== lastExternalRef.current) {
      lastExternalRef.current = externalPrompt;
      submitPrompt(externalPrompt);
      onConsumedExternal?.();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [externalPrompt]);

  const last = turns[turns.length - 1];
  const priorTurns = turns.slice(0, -1);

  return (
    <div
      className="space-y-2.5 rounded-lg border border-border/80 bg-bg/80 p-2.5"
      data-testid={`tile-followup-${item.id}`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex items-center gap-1.5 text-[12px] font-medium text-fg">
          <Sparkles className="size-3.5 shrink-0 text-accent" strokeWidth={2} aria-hidden />
          Refine or drill down
        </span>
        <div className="flex items-center gap-2 text-[11.5px]">
          {turns.length > 0 && (
            <button
              type="button"
              onClick={() => {
                lastExternalRef.current = null;
                reset();
              }}
              className="inline-flex items-center gap-1 text-muted hover:text-fg cursor-pointer"
            >
              <X className="size-3" aria-hidden />
              Clear thread
            </button>
          )}
          <Link
            prefetch={false}
            href={`/ask?q=${encodeURIComponent(draft.trim() ? `For "${item.title}": ${draft.trim()}` : `Explore "${item.title}" in detail`)}`}
            onClick={() => {
              const prompt = draft.trim()
                ? `For "${item.title}": ${draft.trim()}`
                : `Explore "${item.title}" in detail`;
              portToAsk(
                insightTilePortPayload(
                  { id: item.id, title: item.title, group: item.group },
                  data,
                  {
                    autoSubmit: true,
                    matchQuery: prompt,
                    priorTurns: turns
                      .filter((t) => t.answer?.direct_answer)
                      .map((t) => ({ question: t.question, answer: t.answer!.direct_answer! })),
                  },
                ),
              );
            }}
            className="inline-flex items-center gap-1 text-accent hover:underline"
          >
            Open in Ask
            <ArrowUpRight className="size-3 shrink-0" aria-hidden />
          </Link>
        </div>
      </div>

      {/* Inline refinement input */}
      <form
        onSubmit={(e) => {
          e.preventDefault();
          submitPrompt(draft);
        }}
        className="flex items-center gap-1.5 rounded-md border border-border bg-surface/60 px-2.5 py-1 focus-within:border-border-strong"
      >
        <input
          type="text"
          value={draft}
          onChange={(e) => setDraft(e.target.value)}
          disabled={busy}
          placeholder="Refine or drill down (e.g. break down by supplier, last 90 days)"
          aria-label={`Refine ${item.title}`}
          data-testid={`tile-followup-input-${item.id}`}
          className="h-7 min-w-0 flex-1 bg-transparent text-[12.5px] text-fg outline-none placeholder:text-faint"
        />
        {busy ? (
          <button
            type="button"
            onClick={stop}
            className="inline-flex h-6 items-center gap-1 rounded-md border border-border bg-bg px-2 text-[11.5px] font-medium text-fg hover:bg-hover cursor-pointer"
          >
            <Square className="size-2.5 shrink-0" aria-hidden />
            Stop
          </button>
        ) : (
          <button
            type="submit"
            disabled={!draft.trim()}
            aria-label={`Send follow-up for ${item.title}`}
            data-testid={`tile-followup-submit-${item.id}`}
            className={cn(
              "inline-flex h-6 items-center gap-1 rounded-md px-2 text-[11.5px] font-medium transition-colors cursor-pointer disabled:cursor-default disabled:opacity-45",
              draft.trim() ? "bg-fg text-bg hover:opacity-90" : "border border-border bg-bg text-muted",
            )}
          >
            <Send className="size-3 shrink-0" strokeWidth={2} aria-hidden />
            Refine
          </button>
        )}
      </form>

      {/* Quick Refinement Chips */}
      <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Quick refinements">
        {chips.map((chip) => (
          <button
            key={chip}
            type="button"
            disabled={busy}
            onClick={() => submitPrompt(chip)}
            data-testid={`tile-chip-${item.id}-${chip.toLowerCase().replace(/[^a-z0-9]+/g, "-")}`}
            className="inline-flex h-6 items-center rounded-md border border-border/80 bg-surface/50 px-2 text-[11.5px] text-muted transition-colors hover:border-border-strong hover:bg-hover hover:text-fg disabled:opacity-50 cursor-pointer"
          >
            {chip}
          </button>
        ))}
      </div>

      {/* Multi-Turn History & Active Answer */}
      {priorTurns.length > 0 && (
        <div className="space-y-1 border-t border-border/60 pt-2 text-[11.5px] text-muted">
          {priorTurns.map((t, idx) => (
            <div key={t.id ?? idx} className="truncate">
              <span className="font-medium text-fg">Turn {idx + 1}:</span> {t.question}
            </div>
          ))}
        </div>
      )}

      {last && (
        <div className="space-y-2 border-t border-border/60 pt-2.5" data-testid={`tile-followup-result-${item.id}`}>
          <div className="flex items-center justify-between gap-2 text-[12px]">
            <span className="font-medium text-fg">{last.question}</span>
            {busy && <Loader2 className="size-3.5 shrink-0 animate-spin text-muted" aria-hidden />}
          </div>
          <PinnedHere.Provider value={onPinned ?? (() => undefined)}>
            <AnswerCard
              turn={last}
              onRetry={() => retry(last)}
              onAsk={busy ? undefined : (next) => followUp(next, last)}
            />
          </PinnedHere.Provider>
        </div>
      )}
    </div>
  );
}
