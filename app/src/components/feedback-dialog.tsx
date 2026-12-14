"use client";

import { MessageSquareText } from "@/lib/icons";
import { createContext, useContext, useEffect, useMemo, useState } from "react";
import { fastLazy } from "@/lib/fast-lazy";
import { useShortcut } from "@/lib/platform";
import { useReturnFocus } from "@/lib/return-focus";

/** The sheet itself loads when it is first opened or hovered, staying out of initial load with 0ms Suspense throttle. */
const FeedbackSheet = fastLazy(() => import("./feedback-sheet").then((m) => m.default));

export function preloadFeedbackSheet(): void {
  void FeedbackSheet.preload();
}

/** The record a page shows, read from its path (the same on every OS: app paths only). */
export function recordOfPage(path: string, params?: URLSearchParams | null): { object_type: string; object_id: string; label: string } | null {
  const seg = path.split("/").filter(Boolean).map((s) => {
    try {
      return decodeURIComponent(s);
    } catch {
      return s;
    }
  });
  const named: Record<string, string> = { po: "PurchaseOrder", ao: "AssemblyOrder", so: "SalesOrder", customer: "Customer", supplier: "Supplier" };
  if (seg[0] === "object" && seg.length >= 3) return { object_type: seg[1], object_id: seg.slice(2).join("/"), label: `${seg[1]} ${seg.slice(2).join("/")}` };
  if (named[seg[0]] && seg[1]) return { object_type: named[seg[0]], object_id: seg[1], label: `${named[seg[0]].replace(/([a-z])([A-Z])/g, "$1 $2")} ${seg[1]}` };
  const handle = seg[0] === "source" ? params?.get("handle") : null;
  if (handle) return { object_type: "Source", object_id: handle.slice(0, 200), label: "This source" };
  return null;
}

/** The Ask answer a page has on screen: what feedback given there is about. */
export type AnswerOnScreen = { answer_id: string; question: string };

let onScreen: AnswerOnScreen | null = null;

/** The answer on screen now (the page that shows it says so with `useAnswerOnScreen`). */
export function answerOnScreen(): AnswerOnScreen | null {
  return onScreen;
}

/** A page showing an Ask answer says which one while it is shown; feedback given meanwhile
 *  carries its id (the server keeps it only when it is the writer's own answer). */
export function useAnswerOnScreen(answer: AnswerOnScreen | null) {
  const id = answer?.answer_id ?? null;
  const question = answer?.question ?? "";
  useEffect(() => {
    if (!id || !/^[A-Za-z0-9_-]{1,80}$/.test(id)) {
      onScreen = null;
      return;
    }
    const mine = { answer_id: id, question };
    onScreen = mine;
    return () => {
      if (onScreen === mine) onScreen = null;
    };
  }, [id, question]);
}

const Ctx = createContext<{ open: () => void; preload?: () => void }>({ open: () => undefined });

export function useFeedbackDialog() {
  return useContext(Ctx);
}

/** True when the key press is typed into a field (the shortcut leaves typing alone). */
function typing(e: KeyboardEvent): boolean {
  const t = e.target as HTMLElement | null;
  return !!t && (t.isContentEditable || ["INPUT", "TEXTAREA", "SELECT"].includes(t.tagName));
}

/** The shortcut: Ctrl+Shift+F (⌘⇧F on a Mac), or "f" when nothing is being typed. */
export function isFeedbackShortcut(e: KeyboardEvent): boolean {
  const key = e.key.toLowerCase();
  if ((e.metaKey || e.ctrlKey) && e.shiftKey && !e.altKey && key === "f") return true;
  return key === "f" && !e.metaKey && !e.ctrlKey && !e.altKey && !e.shiftKey && !typing(e);
}

/** The global Feedback entry: the sidebar item and the shortcut open one sheet, anywhere. */
export function FeedbackProvider({ children }: { children: React.ReactNode }) {
  const [open, setOpen] = useState(false);
  useEffect(() => {
    function onKey(e: KeyboardEvent) {
      if (e.defaultPrevented || !isFeedbackShortcut(e)) return;
      if (document.querySelector("[role=dialog]")) return; // another sheet or the palette is open
      e.preventDefault();
      setOpen(true);
    }
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  const value = useMemo(() => ({ open: () => setOpen(true), preload: preloadFeedbackSheet }), []);
  useReturnFocus(open);
  return (
    <Ctx.Provider value={value}>
      {children}
      {open && (
        <FeedbackSheet onClose={() => setOpen(false)} />
      )}
    </Ctx.Provider>
  );
}

/** The sidebar's Feedback entry, with its shortcut. */
export function FeedbackButton() {
  const { open } = useFeedbackDialog();
  const { mod } = useShortcut();
  return (
    <button
      type="button"
      onClick={open}
      title={`Give feedback (F, or ${mod === "⌘" ? "⌘⇧F" : "Ctrl+Shift+F"})`}
      className="group flex h-8 w-full items-center gap-2.5 rounded-md px-2.5 text-left text-[13px] text-fg/80 hover:bg-hover hover:text-fg max-xl:justify-center max-xl:px-0 cursor-pointer"
      data-testid="feedback-open"
    >
      <MessageSquareText className="size-4 shrink-0 text-muted group-hover:text-fg" strokeWidth={1.75} aria-hidden />
      <span className="flex-1 truncate max-xl:sr-only">Give feedback</span>
      <kbd className="font-sans text-[11px] leading-4 text-faint max-xl:hidden" aria-hidden>
        F
      </kbd>
    </button>
  );
}
