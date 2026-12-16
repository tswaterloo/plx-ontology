"use client";

import { useCallback, useEffect, useRef, useState, type ReactNode } from "react";
import { SafeBoundary } from "./ui/safe-boundary";

// A file the Ask made, beside the conversation on a wide window (as Claude shows an artifact):
// the chat on the left stays visible and usable, the file on the right, the line between them
// dragged (or moved with the arrow keys) to share the width. Narrower windows keep the full
// reader; a phone keeps its sheet; the panel's own Expand is full screen.

/** Wide enough for the conversation and a file side by side. */
export const SPLIT_QUERY = "(min-width: 1180px)";
const WIDTH_KEY = "plx.ask.split-width";
/** The panel's share of the workspace, in percent: each side keeps a usable width. */
export const SPLIT_MIN = 32;
export const SPLIT_MAX = 68;
const SPLIT_DEFAULT = 52;
const KEY_STEP = 2;
/** The narrowest each side gets, whatever the share. */
export const CHAT_MIN_PX = 520;
export const PANEL_MIN_PX = 380;

export function clampSplit(pct: number): number {
  if (!Number.isFinite(pct)) return SPLIT_DEFAULT;
  return Math.min(SPLIT_MAX, Math.max(SPLIT_MIN, Math.round(pct * 10) / 10));
}

/** Whether the window is wide enough for the split (null until known). */
export function useWideSplit(): boolean | null {
  const [on, setOn] = useState<boolean | null>(null);
  useEffect(() => {
    const m = window.matchMedia(SPLIT_QUERY);
    const f = () => setOn(m.matches);
    f();
    m.addEventListener("change", f);
    return () => m.removeEventListener("change", f);
  }, []);
  return on;
}

function storedWidth(): number {
  try {
    const raw = window.localStorage.getItem(WIDTH_KEY);
    return raw == null ? SPLIT_DEFAULT : clampSplit(Number(raw));
  } catch {
    return SPLIT_DEFAULT;
  }
}

export function AskSplitPanel({ title, children }: { title: string; children: ReactNode }) {
  const [pct, setPct] = useState<number>(SPLIT_DEFAULT);
  const [dragging, setDragging] = useState(false);
  const panel = useRef<HTMLElement>(null);
  useEffect(() => setPct(storedWidth()), []);
  const keep = useCallback((next: number) => {
    const v = clampSplit(next);
    setPct(v);
    try {
      window.localStorage.setItem(WIDTH_KEY, String(v));
    } catch {
      // storage restricted: the width holds for this visit
    }
  }, []);
  const fromPointer = (clientX: number) => {
    const box = panel.current?.parentElement?.getBoundingClientRect();
    if (!box || box.width <= 0) return;
    keep(((box.right - clientX) / box.width) * 100);
  };

  return (
    <aside
      ref={panel}
      aria-label={`File: ${title}`}
      data-testid="ask-split-panel"
      className="relative flex min-h-0 shrink-0 flex-col border-l border-border bg-bg"
      // the conversation keeps a readable column and the file a usable one at any window width
      style={{ width: `${pct}%`, minWidth: PANEL_MIN_PX, maxWidth: `calc(100% - ${CHAT_MIN_PX}px)` }}
    >
      <div
        role="separator"
        aria-orientation="vertical"
        aria-label="Resize the file panel"
        aria-valuemin={SPLIT_MIN}
        aria-valuemax={SPLIT_MAX}
        aria-valuenow={pct}
        tabIndex={0}
        data-testid="ask-split-handle"
        className="absolute inset-y-0 -left-1.5 z-10 w-3 cursor-col-resize touch-none outline-none after:absolute after:inset-y-0 after:left-1/2 after:w-px after:-translate-x-1/2 after:bg-transparent hover:after:bg-border-strong focus-visible:after:bg-accent"
        onPointerDown={(e) => {
          e.preventDefault();
          e.currentTarget.setPointerCapture(e.pointerId);
          setDragging(true);
        }}
        onPointerMove={(e) => {
          if (dragging) fromPointer(e.clientX);
        }}
        onPointerUp={(e) => {
          e.currentTarget.releasePointerCapture?.(e.pointerId);
          setDragging(false);
        }}
        onPointerCancel={() => setDragging(false)}
        onKeyDown={(e) => {
          if (e.key === "ArrowLeft") keep(pct + KEY_STEP);
          else if (e.key === "ArrowRight") keep(pct - KEY_STEP);
          else if (e.key === "Home") keep(SPLIT_MAX);
          else if (e.key === "End") keep(SPLIT_MIN);
          else return;
          e.preventDefault();
        }}
      />
      {/* while the line is dragged a page in a frame must not take the pointer */}
      <div className={dragging ? "pointer-events-none flex min-h-0 flex-1 flex-col select-none" : "flex min-h-0 flex-1 flex-col"}>
        <SafeBoundary label="This file">{children}</SafeBoundary>
      </div>
    </aside>
  );
}
