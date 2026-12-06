"use client";

// A table wider than its column scrolls inside it; this says so. While columns are cut off on
// the right a thin solid line marks the cut edge (on the left once scrolled), and a line under the table
// says there are more columns and moves to them (12-05 owner: a table cut at the column edge
// must show it). Nothing shows when the whole table fits.

import { useEffect, useRef, useState, type ReactNode } from "react";

type Edges = { overflow: boolean; left: boolean; right: boolean };

const EDGE = "pointer-events-none absolute inset-y-0 w-px bg-border";

export function TableScrollCue({ className, testId, children }: { className?: string; testId?: string; children: ReactNode }) {
  const ref = useRef<HTMLDivElement>(null);
  const [edges, setEdges] = useState<Edges>({ overflow: false, left: false, right: false });
  useEffect(() => {
    const el = ref.current;
    if (!el) return;
    const measure = () => {
      const overflow = el.scrollWidth - el.clientWidth > 1;
      const next = { overflow, left: overflow && el.scrollLeft > 1, right: overflow && el.scrollLeft + el.clientWidth < el.scrollWidth - 1 };
      setEdges((e) => (e.overflow === next.overflow && e.left === next.left && e.right === next.right ? e : next));
    };
    measure();
    el.addEventListener("scroll", measure, { passive: true });
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(measure) : null;
    ro?.observe(el);
    if (el.firstElementChild) ro?.observe(el.firstElementChild);
    return () => {
      el.removeEventListener("scroll", measure);
      ro?.disconnect();
    };
  }, []);
  const move = () => {
    const el = ref.current;
    if (!el) return;
    if (edges.right) el.scrollBy({ left: Math.max(120, el.clientWidth * 0.8), behavior: "smooth" });
    else el.scrollTo({ left: 0, behavior: "smooth" });
  };
  return (
    <>
      <div className="relative min-w-0">
        <div ref={ref} className={className} data-testid={testId}>
          {children}
        </div>
        {edges.left && (
          <span aria-hidden className={`${EDGE} left-0`} />
        )}
        {edges.right && (
          <span
            aria-hidden
            data-testid="table-scroll-fade"
            className={`${EDGE} right-0`}
          />
        )}
      </div>
      {edges.overflow && (
        <div className="mt-1.5 flex justify-end">
          <button
            type="button"
            onClick={move}
            data-testid="table-scroll-hint"
            className="inline-flex items-center gap-1 rounded-md px-1.5 py-0.5 text-[12.5px] text-muted transition-colors hover:bg-hover hover:text-fg cursor-pointer"
          >
            {edges.right ? "More columns: scroll right" : "Back to the first columns"}
          </button>
        </div>
      )}
    </>
  );
}
