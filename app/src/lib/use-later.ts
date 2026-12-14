"use client";

import { useCallback, useEffect, useRef } from "react";

/** ``later(fn, ms)``: a timer a component sets (a "Copied" flag's reset), cleared when the
 *  component goes, so none fires a state update into a view that is gone. */
export function useLater(): (fn: () => void, ms: number) => void {
  const timers = useRef(new Set<ReturnType<typeof setTimeout>>());
  useEffect(() => {
    const pending = timers.current;
    return () => {
      pending.forEach((t) => clearTimeout(t));
      pending.clear();
    };
  }, []);
  return useCallback((fn: () => void, ms: number) => {
    const t = setTimeout(() => {
      timers.current.delete(t);
      fn();
    }, ms);
    timers.current.add(t);
  }, []);
}
