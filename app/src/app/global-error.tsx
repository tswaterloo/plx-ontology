"use client";

import "./globals.css";

// No inline styles: the CSP allows only nonce-stamped styles, and this page replaces the
// root layout. The app's stylesheet is imported for its classes; unstyled it still reads.
export default function GlobalError({ reset }: { error: Error; reset: () => void }) {
  return (
    <html lang="en-CA">
      <body className="bg-sidebar text-foreground antialiased">
        <main role="alert" className="flex min-h-dvh flex-col items-center justify-center px-6 py-16">
          <div className="flex w-full max-w-[340px] flex-col items-center rounded-[8px] border border-border bg-card px-6 pt-7 pb-6 text-center shadow-sm">
            <h1 className="text-[15px] leading-5 font-semibold text-foreground">The Workbench hit a problem</h1>
            <p className="mt-1 text-[13px] leading-5 text-muted-foreground">Try again; if it keeps happening, tell the Workbench team.</p>
            <button
              type="button"
              onClick={reset}
              className="mt-5 inline-flex h-8 items-center rounded-[6px] bg-primary px-3 text-[13px] font-medium text-primary-foreground hover:bg-primary-hover cursor-pointer"
            >
              Try again
            </button>
          </div>
        </main>
      </body>
    </html>
  );
}
