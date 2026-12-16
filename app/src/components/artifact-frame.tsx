"use client";

import { useEffect, useRef, useState } from "react";
import { fetchApiFile } from "@/lib/api";
import { plainError } from "@/lib/errors";

// An interactive page the Ask built (a made file's or a shared item's), run in a frame with no
// same-origin access, no parent and no referrer, under the page's own policy (the API's
// response carries it; a srcdoc or blob frame would take the app's policy instead).
//
// A frame's own request carries no sign-in header, and a person signed in with Microsoft is
// known by that header alone, so the frame is never pointed at the page's route bare (12-15:
// every real person saw `sign_in_required` in the panel). The app asks for a one-time view
// with its signed-in read (`<route>/artifact-view`, operator_api/artifact_views.py) and frames
// the URL it answers: the page's own route with the view, good once and for a minute. Each
// frame shown asks for its own.

const PAGE_RE = /^\/api\/(?:instruct\/files\/f_[0-9a-f]{24}|shared\/items\/s_[0-9a-f]{24})\/artifact\.html$/;
const VIEW_RE = /^\?view=[A-Za-z0-9_-]{43}$/;

/** The page route a frame may show (a made page's or a shared page's own), else null. */
export function pageRoute(src: string | null | undefined): string | null {
  return src && PAGE_RE.test(src) ? src : null;
}

/** The view route of a page route. */
export function viewRouteOf(route: string): string {
  return route.replace(/\/artifact\.html$/, "/artifact-view");
}

/** The frame's URL from the view's answer: only the page's own route with a view, else null. */
export function framedUrl(route: string, answer: unknown): string | null {
  const url = answer && typeof answer === "object" ? (answer as { url?: unknown }).url : null;
  if (typeof url !== "string" || !url.startsWith(route)) return null;
  return VIEW_RE.test(url.slice(route.length)) ? url : null;
}

type Shown = { k: "opening" } | { k: "ready"; url: string } | { k: "failed"; message: string };

export function ArtifactFrame({
  title,
  src,
  className = "min-h-0 w-full flex-1 border-0 bg-bg",
  testId = "side-panel-artifact",
}: {
  title: string;
  /** the page's own route (`/api/instruct/files/<id>/artifact.html` or a shared item's) */
  src: string;
  className?: string;
  testId?: string;
}) {
  const route = pageRoute(src);
  const [shown, setShown] = useState<Shown>({ k: "opening" });
  const [attempt, setAttempt] = useState(0);
  const loads = useRef(0);
  const [gone, setGone] = useState(false);

  useEffect(() => {
    if (!route) return;
    const ctl = new AbortController();
    loads.current = 0;
    setShown({ k: "opening" });
    fetchApiFile(viewRouteOf(route), ctl.signal)
      .then((res) => res.json())
      .then((answer) => {
        if (ctl.signal.aborted) return;
        const url = framedUrl(route, answer);
        setShown(url ? { k: "ready", url } : { k: "failed", message: "The server's answer did not name this page." });
      })
      .catch((err) => {
        if (!ctl.signal.aborted) setShown({ k: "failed", message: plainError(err) });
      });
    return () => ctl.abort();
  }, [route, attempt]);

  if (!route)
    return (
      <p role="alert" data-testid={`${testId}-refused`} className="p-4 text-[12.5px] text-muted">
        This page can&apos;t be shown here. Download it to open it.
      </p>
    );
  if (gone)
    return (
      <p role="alert" data-testid={`${testId}-left`} className="p-4 text-[12.5px] text-muted">
        This page tried to leave itself, so it is no longer shown. Download it to look at its code.
      </p>
    );
  if (shown.k === "failed")
    return (
      <div role="alert" data-testid={`${testId}-failed`} className="space-y-2 p-4 text-[12.5px] text-muted">
        <p>The page did not open: {shown.message}</p>
        <button
          type="button"
          onClick={() => setAttempt((n) => n + 1)}
          className="inline-flex h-7 cursor-pointer items-center rounded-lg border border-border px-2 font-medium text-fg hover:bg-surface-2"
        >
          Try again
        </button>
      </div>
    );
  if (shown.k === "opening")
    return (
      <p role="status" aria-busy="true" data-testid={`${testId}-opening`} className="p-4 text-[12.5px] text-muted">
        Opening the page
      </p>
    );
  return (
    <iframe
      title={title}
      src={shown.url}
      sandbox="allow-scripts"
      referrerPolicy="no-referrer"
      data-testid={testId}
      onLoad={() => {
        // only its first load is ever shown: a second is the page having navigated itself
        loads.current += 1;
        if (loads.current > 1) setGone(true);
      }}
      className={className}
    />
  );
}
