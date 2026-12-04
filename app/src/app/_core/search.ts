"use client";

// What the command bar offers for a query: ask it, give it to Assist as a job, the records whose
// names match (server search, exact ids first; it takes a few seconds, so the last results stay
// while typing), and the places to go. Shared by every direction; each draws its own bar.
import { useCallback, useEffect, useState } from "react";
import { peekFresh, requestAssistJob, suggest } from "@/lib/api";
import { searchTermOf } from "@/lib/format";
import type { SuggestResponse } from "@/lib/types";
import { say } from "./run";

export type Hit = SuggestResponse["suggestions"][number];

export function useRecordSearch(q: string) {
  const [hits, setHits] = useState<Hit[] | null>(null);
  const [searching, setSearching] = useState(false);
  const [searchError, setSearchError] = useState<string | null>(null);
  const [retryState, setRetryState] = useState<{ q: string; n: number }>({ q: "", n: 0 });
  const retrySearch = useCallback(() => {
    setRetryState((prev) => ({ q, n: prev.q === q ? prev.n + 1 : 1 }));
  }, [q]);
  const attempt = retryState.q === q ? retryState.n : 0;
  useEffect(() => {
    setSearchError(null);
    const term = q.trim();
    if (term.length < 2) {
      setHits(null);
      setSearching(false);
      return;
    }
    if (attempt === 0) {
      const cached = peekFresh?.<SuggestResponse>(`/api/suggest?q=${encodeURIComponent(searchTermOf(term).slice(0, 100))}&limit=8`);
      if (cached) {
        setHits(cached.suggestions);
        setSearching(false);
        return;
      }
    }
    const ctl = new AbortController();
    const t = setTimeout(() => {
      setSearching(true);
      setSearchError(null);
      suggest(term, ctl.signal, 8)
        .then((r) => {
          if (ctl.signal.aborted) return;
          setHits(r.suggestions);
          setSearchError(null);
        })
        .catch((e) => {
          if (ctl.signal.aborted || (e instanceof DOMException && e.name === "AbortError")) return;
          setHits(null);
          setSearchError(say(e) || "Record search failed.");
        })
        .finally(() => {
          if (!ctl.signal.aborted) setSearching(false);
        });
    }, 120);
    return () => { clearTimeout(t); ctl.abort(); };
  }, [q, attempt]);
  return { hits, searching, searchError, retrySearch };
}

/** Start a real Assist job from a sentence; reports what happened in plain words. */
export async function startJob(text: string): Promise<{ ok: boolean; message: string; id?: string }> {
  try { const j = await requestAssistJob(text.trim()); return { ok: true, message: "Assist started the job.", id: j.job_id }; }
  catch (e) { return { ok: false, message: say(e) }; }
}
