"use client";

import Link from "next/link";
import { useEffect } from "react";
import { AlertTriangle, RotateCw } from "@/lib/icons";

/** Route-level error boundary inside the (w) shell slot so a render error never tears down WShell navigation. */
export default function WorkspaceRouteError({
  error,
  reset,
}: {
  error: Error & { digest?: string };
  reset: () => void;
}) {
  useEffect(() => {
    // Keep the underlying error visible in devtools without leaking raw details into the UI.
    console.error("Workspace route error:", error);
  }, [error]);

  return (
    <div
      role="alert"
      data-testid="workspace-route-error"
      className="flex min-h-[60vh] flex-1 items-center justify-center px-6 py-12"
    >
      <div className="w-full max-w-[460px] space-y-4 rounded-2xl border border-border bg-bg p-6 shadow-sm">
        <div className="flex items-start gap-3">
          <span className="mt-0.5 inline-flex size-9 shrink-0 items-center justify-center rounded-xl bg-late/10 text-late">
            <AlertTriangle className="size-4.5" strokeWidth={2} aria-hidden />
          </span>
          <div className="min-w-0 space-y-1">
            <h1 className="text-[16px] font-semibold tracking-[-0.015em] text-fg">
              This page could not be displayed
            </h1>
            <p className="text-[13px] leading-5 text-muted">
              The rest of Workbench is still working. Try reloading this view or head back to Home.
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2 pt-1">
          <button
            type="button"
            onClick={reset}
            data-testid="workspace-route-error-retry"
            className="inline-flex h-7 cursor-pointer select-none items-center justify-center gap-1.5 whitespace-nowrap rounded-md bg-accent px-2.5 text-[12.5px] font-medium text-accent-fg shadow-[inset_0_1px_0_rgba(255,255,255,0.14),0_1px_2px_rgba(0,0,0,0.16)] transition-[color,background-color,border-color,transform,opacity] duration-[130ms] hover:brightness-[1.08] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 active:scale-[0.972]"
          >
            <RotateCw className="size-3.5" strokeWidth={2} aria-hidden />
            Try again
          </button>
          <Link
            href="/"
            prefetch={false}
            className="inline-flex h-7 cursor-pointer select-none items-center justify-center gap-1.5 whitespace-nowrap rounded-md border border-border bg-surface px-2.5 text-[12.5px] font-medium text-fg transition-[color,background-color,border-color,transform,opacity] duration-[130ms] hover:border-border-strong hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 active:scale-[0.972]"
          >
            Back to Home
          </Link>
        </div>
      </div>
    </div>
  );
}
