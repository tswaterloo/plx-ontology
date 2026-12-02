"use client";

// In-Place Refine bar rendered directly inside Assist cards so operators can move a draft
// or quote from 80% -> 100% without leaving Assist. Calls POST /api/assist/items/{id}/refine,
// applies the preview to the card's live editable state, and provides a crisp Before / After
// diff toggle plus 1-click Revert before the user triggers Approve / Confirm.
import { ArrowUp, Check, ChevronDown, ChevronUp, Loader2, RotateCcw, Sparkles } from "@/lib/icons";
import { useEffect, useState } from "react";
import { refineAssistItem, type AssistRefineChange, type AssistRefineResponse } from "@/lib/api";
import { plainError } from "@/lib/errors";

export type RefineSnapshot = {
  body: string;
  subject: string;
  to: string[];
  cc: string[];
  fxRate?: number | null;
  fxSource?: string;
  fxDate?: string;
  lines?: Record<string, unknown>[];
};

type DiffRecord = {
  instruction: string;
  before: RefineSnapshot;
  after: RefineSnapshot;
  changes: AssistRefineChange[];
  note: string;
};

type DiffLine = { kind: "same" | "removed" | "added"; text: string };

/** Compute a simple readable line-by-line diff between two draft bodies. */
export function computeLineDiff(beforeText: string, afterText: string): DiffLine[] {
  const a = (beforeText || "").replace(/\r/g, "").split("\n");
  const b = (afterText || "").replace(/\r/g, "").split("\n");
  const m = a.length;
  const n = b.length;
  // LCS dynamic programming table (drafts are short, typically < 100 lines)
  const dp: number[][] = Array.from({ length: m + 1 }, () => Array<number>(n + 1).fill(0));
  for (let i = m - 1; i >= 0; i -= 1) {
    for (let j = n - 1; j >= 0; j -= 1) {
      dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const out: DiffLine[] = [];
  let i = 0;
  let j = 0;
  while (i < m && j < n) {
    if (a[i] === b[j]) {
      out.push({ kind: "same", text: a[i] });
      i += 1;
      j += 1;
    } else if (dp[i + 1][j] >= dp[i][j + 1]) {
      out.push({ kind: "removed", text: a[i] });
      i += 1;
    } else {
      out.push({ kind: "added", text: b[j] });
      j += 1;
    }
  }
  while (i < m) {
    out.push({ kind: "removed", text: a[i] });
    i += 1;
  }
  while (j < n) {
    out.push({ kind: "added", text: b[j] });
    j += 1;
  }
  return out;
}

export function InPlaceRefineBar({
  itemId,
  kind,
  title,
  contextSummary = "",
  facts = [],
  current,
  onApply,
  readOnly = false,
  className = "",
}: {
  itemId: string;
  kind: "draft" | "piece" | "item" | "suggestion";
  title: string;
  contextSummary?: string;
  facts?: string[];
  current: RefineSnapshot;
  onApply: (next: RefineSnapshot, response: AssistRefineResponse) => void;
  readOnly?: boolean;
  className?: string;
}) {
  const [instruction, setInstruction] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [lastDiff, setLastDiff] = useState<DiffRecord | null>(null);
  const [showDiff, setShowDiff] = useState(true);

  useEffect(() => {
    setInstruction("");
    setError(null);
    setLastDiff(null);
    setShowDiff(true);
  }, [itemId]);

  if (readOnly) return null;

  const submit = async () => {
    const trimmed = instruction.trim();
    if (!trimmed || busy) return;
    setBusy(true);
    setError(null);
    const beforeSnapshot: RefineSnapshot = {
      body: current.body,
      subject: current.subject,
      to: [...current.to],
      cc: [...current.cc],
      fxRate: current.fxRate,
      fxSource: current.fxSource,
      fxDate: current.fxDate,
      lines: current.lines ? current.lines.map((l) => ({ ...l })) : undefined,
    };
    try {
      const res = await refineAssistItem(itemId, {
        instruction: trimmed,
        body: current.body,
        subject: current.subject,
        to: current.to,
        cc: current.cc,
        kind,
        title,
        context_summary: contextSummary,
        facts,
        lines: current.lines,
        fx_rate: current.fxRate ?? undefined,
        fx_source: current.fxSource ?? "",
        fx_date: current.fxDate ?? "",
      });
      const afterSnapshot: RefineSnapshot = {
        body: res.body,
        subject: res.subject ?? current.subject,
        to: res.to ?? current.to,
        cc: res.cc ?? current.cc,
        fxRate: res.fx_rate ?? current.fxRate,
        fxSource: res.fx_source ?? current.fxSource,
        fxDate: res.fx_date ?? current.fxDate,
        lines: res.lines?.length ? res.lines : current.lines,
      };
      onApply(afterSnapshot, res);
      setLastDiff({
        instruction: trimmed,
        before: beforeSnapshot,
        after: afterSnapshot,
        changes: res.changes ?? [],
        note: res.note ?? "",
      });
      setShowDiff(true);
      setInstruction("");
    } catch (e) {
      setError(plainError(e));
    } finally {
      setBusy(false);
    }
  };

  const revert = () => {
    if (!lastDiff) return;
    const restored = lastDiff.before;
    onApply(restored, {
      item_id: itemId,
      body: restored.body,
      subject: restored.subject,
      to: restored.to,
      cc: restored.cc,
      lines: restored.lines ?? [],
      fx_rate: restored.fxRate ?? null,
      fx_source: restored.fxSource ?? "",
      fx_date: restored.fxDate ?? "",
      changes: [],
      engine: "reverted",
      note: "",
    });
    setLastDiff(null);
  };

  const bodyLines = lastDiff ? computeLineDiff(lastDiff.before.body, lastDiff.after.body) : [];
  const subjectChanged = Boolean(lastDiff && lastDiff.before.subject !== lastDiff.after.subject);
  const ccChanged = Boolean(lastDiff && lastDiff.before.cc.join(", ") !== lastDiff.after.cc.join(", "));
  const fxChanged = Boolean(lastDiff && lastDiff.before.fxRate !== lastDiff.after.fxRate);

  return (
    <div
      className={`space-y-2.5 rounded-[11px] border border-[var(--w-line)] bg-[var(--w-well)]/55 px-3.5 py-2.5 ${className}`}
      data-testid="in-place-refine-bar"
    >
      <div className="flex items-center gap-2">
        <Sparkles className="size-4 shrink-0 text-[var(--w-accent)]" aria-hidden />
        <label htmlFor={`refine-input-${itemId}`} className="sr-only">
          Refine this draft in place
        </label>
        <input
          id={`refine-input-${itemId}`}
          type="text"
          value={instruction}
          disabled={busy}
          data-testid="in-place-refine-input"
          onChange={(e) => setInstruction(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              void submit();
            }
          }}
          placeholder="Tell the assistant how to adjust this draft or quote... e.g. 'swap packaging, soften paragraph 2, CC purchasing'"
          className="h-8 min-w-0 flex-1 rounded-[8px] border border-[var(--w-line-2)] bg-[var(--w-canvas)] px-2.5 text-[13.5px] text-[var(--w-ink)] outline-none placeholder:text-[var(--w-ink-3)] focus:border-[var(--w-accent)]"
        />
        <button
          type="button"
          onClick={() => void submit()}
          disabled={!instruction.trim() || busy}
          data-testid="in-place-refine-submit"
          className="btn btn-primary btn-sm shrink-0 inline-flex items-center gap-1"
        >
          {busy ? <Loader2 className="size-3.5 animate-spin" /> : <ArrowUp className="size-3.5" />}
          <span>{busy ? "Refining..." : "Refine"}</span>
        </button>
      </div>

      {error && (
        <p role="alert" data-testid="in-place-refine-error" className="rounded-[8px] bg-[var(--w-red-tint)] px-2.5 py-1.5 text-[12.5px] text-[var(--w-red)]">
          {error}
        </p>
      )}

      {lastDiff && (
        <div
          className="space-y-2 rounded-[9px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-3"
          data-testid="in-place-refine-result"
        >
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="min-w-0 flex-1">
              <p className="text-[12.5px] font-semibold text-[var(--w-ink)]">
                Refined in place
                <span className="ml-1.5 font-normal text-[var(--w-ink-3)]">&ldquo;{lastDiff.instruction}&rdquo;</span>
              </p>
              {lastDiff.changes.length > 0 && (
                <ul className="mt-1 flex flex-wrap gap-1.5" data-testid="in-place-refine-changes">
                  {lastDiff.changes.map((c, idx) => (
                    <li
                      key={`${c.field}-${idx}`}
                      className="rounded-md border border-[var(--w-line)] bg-[var(--w-well)] px-2 py-0.5 text-[11.5px] text-[var(--w-ink-2)]"
                    >
                      {c.summary}
                    </li>
                  ))}
                </ul>
              )}
              {lastDiff.note && (
                <p className="mt-1 text-[12px] text-[var(--w-amber)]">{lastDiff.note}</p>
              )}
            </div>
            <div className="flex shrink-0 items-center gap-1.5">
              <button
                type="button"
                onClick={() => setShowDiff((v) => !v)}
                aria-expanded={showDiff}
                data-testid="in-place-refine-diff-toggle"
                className="btn btn-quiet btn-sm inline-flex items-center gap-1"
              >
                {showDiff ? <ChevronUp className="size-3.5" aria-hidden /> : <ChevronDown className="size-3.5" aria-hidden />}
                <span>{showDiff ? "Hide Before / After" : "Before / After diff"}</span>
              </button>
              <button
                type="button"
                onClick={revert}
                data-testid="in-place-refine-revert"
                className="btn btn-quiet btn-sm inline-flex items-center gap-1"
              >
                <RotateCcw className="size-3.5" aria-hidden />
                <span>Revert</span>
              </button>
              <button
                type="button"
                onClick={() => setLastDiff(null)}
                data-testid="in-place-refine-keep"
                className="btn btn-sm inline-flex items-center gap-1"
              >
                <Check className="size-3.5" aria-hidden />
                <span>Keep</span>
              </button>
            </div>
          </div>

          {showDiff && (
            <div className="space-y-2 border-t border-[var(--w-line)] pt-2.5 text-[12.5px]" data-testid="in-place-refine-diff">
              {subjectChanged && (
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  <div className="rounded-[7px] bg-[var(--w-red-tint)]/60 px-2.5 py-1.5">
                    <span className="block text-[11px] font-semibold uppercase text-[var(--w-red)]">Before subject</span>
                    <span className="line-through opacity-80">{lastDiff.before.subject || "(empty)"}</span>
                  </div>
                  <div className="rounded-[7px] bg-[var(--w-green-tint)]/60 px-2.5 py-1.5">
                    <span className="block text-[11px] font-semibold uppercase text-[var(--w-green)]">After subject</span>
                    <span className="font-medium">{lastDiff.after.subject}</span>
                  </div>
                </div>
              )}
              {ccChanged && (
                <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                  <div className="rounded-[7px] bg-[var(--w-red-tint)]/60 px-2.5 py-1.5">
                    <span className="block text-[11px] font-semibold uppercase text-[var(--w-red)]">Before CC</span>
                    <span>{lastDiff.before.cc.join(", ") || "(none)"}</span>
                  </div>
                  <div className="rounded-[7px] bg-[var(--w-green-tint)]/60 px-2.5 py-1.5">
                    <span className="block text-[11px] font-semibold uppercase text-[var(--w-green)]">After CC</span>
                    <span className="font-medium">{lastDiff.after.cc.join(", ") || "(none)"}</span>
                  </div>
                </div>
              )}
              {fxChanged && (
                <div className="rounded-[7px] bg-[var(--w-well)] px-2.5 py-1.5 text-[12px]">
                  FX Rate: <span className="num line-through opacity-70">{lastDiff.before.fxRate ?? "—"}</span>
                  {" -> "}
                  <strong className="num text-[var(--w-green)]">{lastDiff.after.fxRate}</strong>
                </div>
              )}
              {lastDiff.before.body !== lastDiff.after.body && (
                <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                  <div className="rounded-[8px] border border-[var(--w-line)] bg-[var(--w-well)]/40 p-2.5" data-testid="in-place-refine-before">
                    <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-[var(--w-ink-3)]">Before</p>
                    <div className="space-y-0.5 whitespace-pre-wrap leading-relaxed text-[var(--w-ink-2)]">
                      {bodyLines
                        .filter((l) => l.kind !== "added")
                        .map((l, idx) => (
                          <div
                            key={`b-${idx}`}
                            className={
                              l.kind === "removed"
                                ? "rounded bg-[var(--w-red-tint)] px-1.5 py-0.5 text-[var(--w-red)] line-through"
                                : "px-1.5"
                            }
                          >
                            {l.text || "\u00A0"}
                          </div>
                        ))}
                    </div>
                  </div>
                  <div className="rounded-[8px] border border-[var(--w-line)] bg-[var(--w-canvas)] p-2.5" data-testid="in-place-refine-after">
                    <p className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-[var(--w-green)]">After</p>
                    <div className="space-y-0.5 whitespace-pre-wrap leading-relaxed text-[var(--w-ink)]">
                      {bodyLines
                        .filter((l) => l.kind !== "removed")
                        .map((l, idx) => (
                          <div
                            key={`a-${idx}`}
                            className={
                              l.kind === "added"
                                ? "rounded bg-[var(--w-green-tint)] px-1.5 py-0.5 font-medium text-[var(--w-green)]"
                                : "px-1.5"
                            }
                          >
                            {l.text || "\u00A0"}
                          </div>
                        ))}
                    </div>
                  </div>
                </div>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}
