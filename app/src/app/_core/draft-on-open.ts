"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { invalidateAssistCaches, requestDraft, type PreparedItem } from "@/lib/api";
import { plainError } from "@/lib/errors";
import { viewingAs } from "@/lib/view-as";

/** An Assist matter id (the server's `matter` path type). A queue card (`ap_...`) is prepared again
 * on open only when the server marked its draft stale (`plan_status` "stale"). */
const MATTER_ID = /^[0-9a-f]{24}$/;
/** Draft states that mean nobody has asked for, or is writing, the draft yet. */
const UNDRAFTED = new Set(["", "none", "planned", "deferred"]);

/** Whether opening this item should ask for its draft: an open mail or Teams conversation (or a
 * follow-up on one we wait for) that has no reply and no question written yet. A failed draft is
 * asked again by the person (the button), never by opening. */
export function wantsDraftOnOpen(item: PreparedItem | null | undefined): boolean {
  if (!item) return false;
  if (item.plan_status === "stale") return item.state === "open" || !item.state;
  if (!MATTER_ID.test(item.item_id)) return false;
  if (item.state !== "open") return false;
  if (item.channel !== "mail" && item.channel !== "teams") return false;
  if (item.kind === "job" || item.kind === "alert") return false;
  if (item.matter_kind === "promise") return false;
  if ((item.body ?? "").trim() || (item.options ?? []).length > 0) return false;
  return UNDRAFTED.has(item.plan_status ?? "");
}

export type DraftOnOpen = {
  /** "preparing": asked and the worker is writing it; "failed": it ended without a draft; "idle": nothing to show. */
  state: "idle" | "preparing" | "failed";
  /** Seconds since the draft was asked for. */
  elapsed: number;
  /** Why it failed, in the person's words. */
  note: string | null;
  /** Ask again after a failure (the person's click). */
  again: () => void;
};

/**
 * The draft of the opened item is built when it is opened, never ahead of time (owner 12-02, the
 * same rule as meeting briefs): the first time an item without a draft is opened here it asks
 * for one, shows "preparing" with the seconds, and re-reads the list every 3 s until the draft or a
 * failure arrives. Viewing as someone else asks for nothing. A draft kept on the matter stays
 * until a newer message arrives.
 */
export function useDraftOnOpen(item: PreparedItem | null | undefined): DraftOnOpen {
  const id = item?.item_id ?? null;
  const asked = useRef<Set<string>>(new Set());
  const [since, setSince] = useState<number | null>(null);
  const [elapsed, setElapsed] = useState(0);
  const [note, setNote] = useState<string | null>(null);
  const working = item?.plan_status === "working";
  const failed = item?.plan_status === "failed";

  const ask = useCallback(
    (itemId: string) => {
      setNote(null);
      setSince(Date.now());
      setElapsed(0);
      requestDraft(itemId).then(
        () => invalidateAssistCaches(),
        (e) => {
          setSince(null);
          setNote(`Could not start the draft: ${plainError(e)}`);
        },
      );
    },
    [],
  );

  // a different item: nothing carries over from the last one
  useEffect(() => {
    setSince(working && item ? Date.now() : null);
    setElapsed(0);
    setNote(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);

  useEffect(() => {
    if (!id || viewingAs() || asked.current.has(id) || !wantsDraftOnOpen(item)) return;
    asked.current.add(id);
    ask(id);
  }, [id, item, ask]);

  // the draft arrived, or the worker said it could not write one
  useEffect(() => {
    if (since === null) return;
    if (item && (item.body ?? "").trim()) setSince(null);
    else if (item && (item.options ?? []).length > 0) setSince(null);
    else if (failed) setSince(null);
  }, [item, failed, since]);

  const active = since !== null || working;
  useEffect(() => {
    if (!active) return;
    const tick = setInterval(() => setElapsed(Math.floor((Date.now() - (since ?? Date.now())) / 1000)), 1000);
    const poll = setInterval(() => {
      if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
      invalidateAssistCaches();
    }, 3000);
    return () => {
      clearInterval(tick);
      clearInterval(poll);
    };
  }, [active, since]);

  // a request the server refused (it says why) is a failure to show, not an idle item with a hidden note
  const state: DraftOnOpen["state"] = active ? "preparing" : failed || note ? "failed" : "idle";
  const why = failed ? (item?.plan_reason ?? "").split(":", 1)[0].replace(/_/g, " ").trim() : "";
  return {
    state,
    elapsed,
    note: note ?? (failed ? `Could not write a draft${why ? ` (${why})` : ""}.` : null),
    again: () => id && !viewingAs() && ask(id),
  };
}
