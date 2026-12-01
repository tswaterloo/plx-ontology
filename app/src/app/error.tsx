"use client";

import { Logo } from "@/components/shell";
import { GENERIC_ERROR } from "@/lib/errors";

// Never render the error itself: no messages, digests or stacks reach the page.
export default function RouteError({ reset }: { error: Error; reset: () => void }) {
  return (
    <div className="flex min-h-dvh flex-col items-center justify-center bg-sidebar px-6 py-16 text-foreground" role="alert">
      <div className="flex w-full max-w-[340px] flex-col items-center rounded-[8px] border border-border bg-card px-6 pt-7 pb-6 text-center shadow-sm">
        <Logo />
        <h1 className="mt-4 text-[15px] leading-5 font-semibold tracking-[-0.01em] text-foreground">This page didn&apos;t load</h1>
        <p className="mt-1 text-[13px] leading-5 text-muted-foreground">{GENERIC_ERROR}</p>
        <div className="mt-5 flex gap-2">
          <a
            href="/"
            className="inline-flex h-8 items-center rounded-[6px] border border-border-strong bg-muted px-3 text-[13px] font-medium text-foreground hover:bg-secondary"
          >
            Open Home
          </a>
          <button
            type="button"
            onClick={reset}
            className="inline-flex h-8 items-center rounded-[6px] bg-primary px-3 text-[13px] font-medium text-primary-foreground hover:bg-primary-hover cursor-pointer"
          >
            Try again
          </button>
        </div>
      </div>
    </div>
  );
}
