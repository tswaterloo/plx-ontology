"use client";

import { Bell, BellRing, Loader2 } from "@/lib/icons";
import { useEffect, useState } from "react";
import { getWatchlist, setFollowing } from "@/lib/api";
import { afterReady } from "@/lib/ready";
import { ApiError, plainError } from "@/lib/errors";
import { cn } from "@/lib/cn";
import { ToolbarButton } from "./ui/toolbar";

/** Follow this record: an alert in your own Watching inbox when it, or anything linked to
 * it, changes. Kept in the Workbench only; nothing is written to a source system. */
export function FollowButton({ objectId }: { objectId: string }) {
  const [on, setOn] = useState<boolean | null>(null);
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState<string | null>(null);

  useEffect(() => {
    const ctl = new AbortController();
    // the button is not the page's content: read when the page is ready and the browser idle, as a read-ahead
    const cancel = afterReady(() => {
      getWatchlist(ctl.signal, true)
        .then((w) => setOn(w.configured ? w.follows.some((f) => f.object_id === objectId) : null))
        .catch(() => setOn(null));
    });
    return () => {
      cancel();
      ctl.abort();
    };
  }, [objectId]);

  if (on === null) return null; // no watchlists on this server, or not read yet
  const toggle = async () => {
    setBusy(true);
    setProblem(null);
    try {
      setOn((await setFollowing(objectId, !on)).following);
    } catch (err) {
      setProblem(err instanceof ApiError && err.detail ? err.detail : plainError(err));
    } finally {
      setBusy(false);
    }
  };
  const Icon = on ? BellRing : Bell;
  // 12-01 walk: Follow failed (422) with only a red tint and a tooltip; the reason is said where it was clicked
  return (
    <span className="relative inline-flex">
    <ToolbarButton
      aria-pressed={on}
      aria-busy={busy || undefined}
      disabled={busy}
      onClick={toggle}
      className={cn(problem ? "text-late" : on && "text-fg")}
      title={problem ?? (on ? "Following: you get alerts when this changes" : "Follow: get alerts when this changes")}
    >
      {busy ? <Loader2 className="animate-spin" aria-hidden /> : <Icon className={cn(on && "fill-current")} strokeWidth={2} aria-hidden />}
      <span className="max-sm:sr-only">{busy ? (on ? "Updating" : "Following") : on ? "Following" : "Follow"}</span>
    </ToolbarButton>
    {problem && (
      <span role="alert" data-testid="follow-problem" className="absolute right-0 top-full z-40 mt-1.5 w-[min(300px,calc(100vw-24px))] rounded-lg border border-border-strong bg-raised px-3 py-2 text-[12.5px] leading-5 text-late shadow-pop">
        Not followed: {problem}
        <button type="button" className="ml-2 font-medium text-muted hover:text-fg" onClick={() => setProblem(null)}>Close</button>
      </span>
    )}
    </span>
  );
}
