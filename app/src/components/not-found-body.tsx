"use client";

import Link from "next/link";
import { useW } from "@/app/(w)/shell";

/** "Page not found" inside the app's frame: the root not-found adds the frame, a page's notFound() is already in it. */
export function NotFoundBody() {
  const { search } = useW();
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <header
        className="sticky top-0 z-20 flex h-12 shrink-0 items-center gap-3 border-b border-border bg-bg px-4 lg:px-5"
        data-toolbar=""
      >
        <h1 className="min-w-0 flex-1 truncate text-[15px] font-semibold tracking-[-0.02em]">
          Page not found
        </h1>
      </header>
      <div className="w-full max-w-[640px] px-6 py-5">
        <p className="text-row text-fg">There is no page at this address.</p>
        <p className="mt-0.5 text-meta text-muted">Check the address or the record number, or search for the record.</p>
        <div className="mt-3 flex flex-wrap gap-2">
          <button
            type="button"
            onClick={search}
            className="inline-flex h-7 cursor-pointer select-none items-center justify-center gap-1.5 whitespace-nowrap rounded-md bg-accent px-2.5 text-[12.5px] font-medium text-accent-fg shadow-[inset_0_1px_0_rgba(255,255,255,0.14),0_1px_2px_rgba(0,0,0,0.16)] transition-[color,background-color,border-color,transform,opacity] duration-[130ms] hover:brightness-[1.08] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 active:scale-[0.972]"
          >
            Search
          </button>
          <Link
            href="/"
            prefetch={false}
            className="inline-flex h-7 cursor-pointer select-none items-center justify-center gap-1.5 whitespace-nowrap rounded-md border border-border bg-surface px-2.5 text-[12.5px] font-medium text-fg transition-[color,background-color,border-color,transform,opacity] duration-[130ms] hover:border-border-strong hover:bg-surface-2 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50 active:scale-[0.972]"
          >
            Open Home
          </Link>
        </div>
      </div>
    </div>
  );
}
