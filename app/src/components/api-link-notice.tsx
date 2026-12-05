"use client";

import { useEffect, useState } from "react";
import { onApiLinkProblem } from "@/lib/api-links";

/** Says when a download or an original did not open (never a silent click). */
export function ApiLinkNotice() {
  const [message, setMessage] = useState<string | null>(null);
  useEffect(() => onApiLinkProblem((p) => setMessage(p.message)), []);
  useEffect(() => {
    if (!message) return;
    const t = setTimeout(() => setMessage(null), 12_000);
    return () => clearTimeout(t);
  }, [message]);
  if (!message) return null;
  return (
    <div role="alert" data-testid="api-link-notice" className="fixed bottom-4 left-1/2 z-50 flex max-w-[520px] -translate-x-1/2 items-start gap-3 border border-[var(--w-line)] bg-[var(--w-canvas)] px-4 py-3 text-[13px] text-[var(--w-ink)] shadow-sm">
      <span>{message}</span>
      <button type="button" className="text-[var(--w-ink-2)] hover:text-[var(--w-ink)]" onClick={() => setMessage(null)}>
        Close
      </button>
    </div>
  );
}
