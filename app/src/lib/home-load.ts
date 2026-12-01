import { getHome } from "@/lib/api";
import { onSessionReset } from "@/lib/session-cache";
import type { HomeResponse } from "@/lib/types";

let homeOnce: Promise<HomeResponse> | null = null;
const homeListeners = new Set<(h: HomeResponse) => void>();

onSessionReset(() => {
  homeOnce = null;
});

export function loadHome(fresh = false): Promise<HomeResponse> {
  if (fresh || !homeOnce) {
    const read = getHome();
    homeOnce = read;
    read.then(
      (h) => {
        if (homeOnce === read) for (const f of homeListeners) f(h);
      },
      () => {
        if (homeOnce === read) homeOnce = null;
      },
    );
  }
  return homeOnce;
}

export function onHomeLoaded(fn: (h: HomeResponse) => void): () => void {
  homeListeners.add(fn);
  return () => {
    homeListeners.delete(fn);
  };
}
