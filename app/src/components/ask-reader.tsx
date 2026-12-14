"use client";

import { createContext, useContext, useLayoutEffect, useRef, useState, type ReactNode } from "react";
import { SafeBoundary } from "./ui/safe-boundary";
import { ArrowLeft } from "@/lib/icons";

type Navigation = {
  trail: HTMLDivElement | null;
  back: React.RefObject<HTMLButtonElement | null>;
  onReturn: () => void;
};

const ReaderNavigation = createContext<Navigation | null>(null);
export const useReaderNavigation = () => useContext(ReaderNavigation);

/** Keep the way out available while a file or the evidence bundle is still loading. */
export function AskReader({ title, onReturn, children }: {
  title?: string;
  onReturn: () => void;
  children: ReactNode;
}) {
  const back = useRef<HTMLButtonElement>(null);
  const [trail, setTrail] = useState<HTMLDivElement | null>(null);
  useLayoutEffect(() => {
    back.current?.focus({ preventScroll: true });
  }, []);

  return (
    <section
      aria-label="Answer reader"
      data-testid="ask-reader"
      className="ask-reader absolute inset-0 z-40 flex min-h-0 flex-col"
      onKeyDown={(event) => {
        if (event.key !== "Escape" || event.defaultPrevented || event.nativeEvent.isComposing) return;
        if (!event.currentTarget.contains(event.target as Node) || document.documentElement.hasAttribute("data-record-open")) return;
        event.stopPropagation();
        onReturn();
      }}
    >
      <nav className="ask-reader-bar" aria-label="Answer navigation">
        <button ref={back} type="button" onClick={onReturn} title="Back to answer (Esc)">
          <ArrowLeft className="size-4" aria-hidden /> Back to answer
        </button>
        {title && <><span aria-hidden>/</span><span className="truncate">{title}</span></>}
        <div className="contents" ref={setTrail} />
      </nav>
      <ReaderNavigation.Provider value={{ trail, back, onReturn }}>
        <div className="min-h-0 flex-1">
          <SafeBoundary label="This view">{children}</SafeBoundary>
        </div>
      </ReaderNavigation.Provider>
    </section>
  );
}
