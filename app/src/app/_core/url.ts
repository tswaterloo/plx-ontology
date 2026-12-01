"use client";

// A piece of page state kept in the address (a filter, a tab), so a reload, a shared link or
// the back button returns to the same view. Unknown values fall back to the default.
import { useSearchParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

export function useUrlState<T extends string>(key: string, fallback: T, allowed: readonly T[]): [T, (v: T) => void] {
  const params = useSearchParams();
  const raw = params.get(key) as T | null;
  const fromUrl: T = raw && allowed.includes(raw) ? raw : fallback;
  const [v, setV] = useState<T>(fromUrl);
  useEffect(() => {
    setV(fromUrl);
  }, [fromUrl]);
  const set = useCallback((next: T) => {
    setV(next);
    const u = new URL(window.location.href);
    if (next === fallback) u.searchParams.delete(key); else u.searchParams.set(key, next);
    window.history.replaceState(window.history.state, "", u);
  }, [key, fallback]);
  return [v, set];
}
