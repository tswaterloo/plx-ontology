"use client";

import { ArrowUpRight, Search } from "@/lib/icons";
import { useEffect, useRef, useState } from "react";
import { cn } from "@/lib/cn";
import type { AskRunExtra } from "@/lib/thread";
import { getAskChats } from "@/lib/api";
import type { AskChats } from "@/lib/types";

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
    label: "Quick",
    speedTag: "Fastest · 1-shot",
    tradeoffHint: "Use Flash when you want one number fast, like a total or a count.",
    hoverDetail: "Quick: one figure, read fast.",
    submitLabel: "Ask",
    inputLabel: "Ask for one figure",
    placeholder: "Ask for a single figure, total or count",
    chipsLabel: "Quick lookups:",
    apiMode: "fast",
    deep: false,
  },
  chat: {
    id: "chat",
    label: "Ask",
    speedTag: "Balanced · SQL + chart",
    tradeoffHint: "Use Chat for most questions: you get the answer, a chart and how it was calculated.",
    hoverDetail: "The answer, a chart and how it was worked out.",
    submitLabel: "Ask",
    inputLabel: "Ask about sales, orders, purchasing or quality",
    placeholder: "Ask about sales, orders, purchasing or quality",
    chipsLabel: "Try asking:",
    apiMode: "auto",
    deep: false,
  },
  agent: {
    id: "agent",
    label: "Deep",
    speedTag: "Deepest · Multi-SQL report",
    tradeoffHint: "Use Agent for why or what-next questions: it looks at the numbers several ways and writes a short report. It takes longer.",
    hoverDetail: "Works through the question in several steps and writes a short report.",
    submitLabel: "Ask",
    inputLabel: "Ask a why or what-next question",
    placeholder: "Ask a why or what-next question",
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

/** The mode the Insights box starts in: the plain ask, or Deep when the person left it on. A
 * stored "flash" (the old three-way switch) reads as the plain ask: the page offers one box and
 * one Deep switch; flash stays a mode of the Ask API for callers that name it. */
export function loadGenieMode(): GenieMode {
  if (typeof window === "undefined") return "chat";
  try {
    const kept = normalizeGenieMode(window.localStorage.getItem(GENIE_MODE_STORAGE_KEY));
    return kept === "flash" ? "chat" : kept;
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
  /** Text put in the box from elsewhere on the page (a card's "Ask about this"): the box takes
   * it, scrolls into view and is focused so the person finishes the question. */
  seed?: { id: number; text: string } | null;
}

/** What Deep does, said on the switch and under the box while it is on. */
export const DEEP_HELP =
  "Deep works through the question in several steps (it looks at the numbers more than one way) and writes a short report. It takes a few minutes; you can ask it to answer early.";

/**
 * The one way to ask on Insights (owner 12-02, Genie One): one box, one Deep switch, and the
 * questions people ask. Each answer shows a chart, the table behind it and how it was worked out.
 * The Ask API's modes stay as they are; this box sends the plain ask, or Deep when switched on.
 */
/** The person's own recent questions, newest first, each once: the latest question of each of
 * their Ask conversations, whole as they asked it. Owner 12-09: no fixed list of questions per
 * department; the chips are what this person asked. */
export function recentChips(chats: AskChats | null | undefined): string[] {
  const seen = new Set<string>();
  const out: string[] = [];
  const own = [...(chats?.chats ?? [])].sort((a, b) => (b.last_at ?? "").localeCompare(a.last_at ?? ""));
  for (const c of own) {
    const q = (c.question ?? "").trim();
    const k = q.toLowerCase();
    if (!q || seen.has(k)) continue;
    seen.add(k);
    out.push(q);
  }
  return out;
}

/** How many recent questions show before "Show all" (display only: Show all lists every one). */
export const RECENT_SHOWN = 3;

export function GenieOneBar({ mode, onModeChange, onSubmitPrompt, seed }: GenieOneBarProps) {
  const [draft, setDraft] = useState("");
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    if (!seed) return;
    setDraft(seed.text);
    const el = input.current;
    if (!el) return;
    el.scrollIntoView?.({ behavior: "smooth", block: "center" });
    el.focus({ preventScroll: true });
    el.setSelectionRange?.(seed.text.length, seed.text.length);
  }, [seed]);
  const [recent, setRecent] = useState<string[] | null>(null);
  const [recentFailed, setRecentFailed] = useState(false);
  const [allRecent, setAllRecent] = useState(false);
  // 12-15 owner walk: the person's questions as big chips read as clutter; folded behind one quiet line
  const [recentOpen, setRecentOpen] = useState(false);
  useEffect(() => {
    const ctl = new AbortController();
    Promise.resolve()
      .then(() => getAskChats(undefined, ctl.signal))
      .then((c) => { if (c.available === false) setRecentFailed(true); else setRecent(recentChips(c)); }, () => { if (!ctl.signal.aborted) setRecentFailed(true); });
    return () => ctl.abort();
  }, []);
  const deep = mode === "agent";

  const submit = (text?: string) => {
    const query = (text ?? draft).trim();
    if (!query) return;
    onSubmitPrompt(query, deep ? "agent" : "chat");
    if (!text) setDraft("");
  };

  return (
    <section
      aria-label="Ask about your numbers"
      data-testid="genie-one-command-strip"
      className="rounded-xl border border-border/80 bg-surface/75 px-3.5 py-3"
    >
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
      >
        <div className="relative min-w-[240px] flex-1">
          <Search
            className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-faint"
            strokeWidth={2}
            aria-hidden
          />
          <input
            ref={input}
            type="text"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            data-testid="genie-one-input"
            aria-label="Ask about sales, orders, purchasing or quality"
            placeholder={deep ? "Ask a why or what-next question" : "Ask about sales, orders, purchasing or quality"}
            className="h-9 w-full rounded-lg border border-border bg-bg pr-3 pl-8 text-[13.5px] text-fg placeholder:text-faint focus:border-accent focus:outline-none"
          />
        </div>
        <button
          type="button"
          role="switch"
          aria-checked={deep}
          onClick={() => onModeChange(deep ? "chat" : "agent")}
          title={DEEP_HELP}
          data-testid="genie-deep-switch"
          className={cn(
            "inline-flex h-9 shrink-0 items-center gap-2 rounded-lg border px-2.5 text-[12.5px] font-medium transition-colors cursor-pointer",
            deep ? "border-accent bg-accent-soft text-accent" : "border-border bg-bg text-muted hover:border-border-strong hover:text-fg",
          )}
        >
          <span
            aria-hidden
            className={cn(
              "relative inline-block h-3.5 w-6 rounded-full transition-colors",
              deep ? "bg-accent" : "bg-border-strong",
            )}
          >
            <span className={cn("absolute top-0.5 size-2.5 rounded-full bg-bg transition-all", deep ? "left-3" : "left-0.5")} />
          </span>
          Deep
        </button>
        <button
          type="submit"
          disabled={!draft.trim()}
          data-testid="genie-one-submit"
          title="Answers with a chart, the table behind it and how it was worked out"
          className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg bg-fg px-3.5 text-[12.5px] font-medium text-bg transition-opacity hover:opacity-90 disabled:cursor-default disabled:opacity-45 cursor-pointer"
        >
          Ask
          <ArrowUpRight className="size-3.5 shrink-0" strokeWidth={2} aria-hidden />
        </button>
      </form>

      {deep && (
        <p data-testid="genie-mode-hint" className="mt-2 text-[12px] leading-5 text-muted">
          {DEEP_HELP}
        </p>
      )}

      <div className="mt-2 space-y-2 border-t border-border/50 pt-2" data-testid="insights-samples">
        {recent && recent.length > 0 ? (
          <div className="text-[12px]">
            <button type="button" aria-expanded={recentOpen} onClick={() => setRecentOpen((v) => !v)} data-testid="genie-one-recent-toggle"
              className="font-medium text-faint hover:text-fg cursor-pointer">
              Your recent questions <span className="num">{recent.length}</span>
            </button>
            {recentOpen && (
              <ul className="mt-1 space-y-0.5" aria-label="Your recent questions" data-testid="genie-one-chips">
                {(allRecent ? recent : recent.slice(0, RECENT_SHOWN)).map((q) => (
                  <li key={q}><SampleButton text={q} onAsk={submit} /></li>
                ))}
                {recent.length > RECENT_SHOWN && (
                  <li>
                    <button type="button" onClick={() => setAllRecent((v) => !v)} data-testid="genie-one-chips-all" className="text-[11.5px] font-medium text-muted hover:text-fg cursor-pointer">
                      {allRecent ? "Fewer" : `Show all ${recent.length}`}
                    </button>
                  </li>
                )}
              </ul>
            )}
          </div>
        ) : recent ? (
          <p className="text-[11.5px] text-faint" data-testid="genie-one-chips-none">The questions you ask show here, to ask again.</p>
        ) : recentFailed ? (
          <p className="text-[11.5px] text-faint" data-testid="genie-one-chips-unread">Your recent questions could not be read just now.</p>
        ) : null}
      </div>
    </section>
  );
}

function SampleButton({ text, onAsk }: { text: string; onAsk: (q: string) => void }) {
  return (
    <button
      type="button"
      onClick={() => onAsk(text)}
      title={text}
      className="block max-w-full truncate text-left text-[12px] text-muted transition-colors hover:text-fg hover:underline cursor-pointer"
    >
      <span className="truncate">{text}</span>
    </button>
  );
}
