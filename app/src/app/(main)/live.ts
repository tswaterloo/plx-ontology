"use client";

import { useCallback, useEffect, useState } from "react";
import { plainError } from "@/lib/errors";

/** A real read with its four states: loading, error, empty (decided by the page), full.
 *  When `initial` provides a synchronous cached value (e.g. `peekFresh`), paints on frame 0
 *  without a loading flash and revalidates quietly in the background. */
export function useLoad<T>(read: (signal: AbortSignal) => Promise<T>, deps: unknown[] = [], initial?: () => T | null | undefined) {
  const [state, setState] = useState<{ data: T | null; error: string | null; loading: boolean }>(() => ({
    data: null,
    error: null,
    loading: true,
  }));
  const [round, setRound] = useState(0);
  useEffect(() => {
    const c = new AbortController();
    const seeded = round === 0 ? initial?.() : undefined;
    if (seeded != null) {
      setState((s) => (s.data === seeded && !s.loading && s.error === null ? s : { data: seeded, error: null, loading: false }));
    } else {
      setState((s) => ({ ...s, loading: s.data === null, error: null }));
    }
    read(c.signal).then(
      (data) => !c.signal.aborted && setState({ data, error: null, loading: false }),
      (e) => !c.signal.aborted && setState({ data: null, error: plainError(e), loading: false }),
    );
    return () => c.abort();
  }, [round, ...deps]); // eslint-disable-line react-hooks/exhaustive-deps
  const retry = useCallback(() => setRound((n) => n + 1), []);
  return { ...state, retry, set: (data: T) => setState({ data, error: null, loading: false }) };
}

const tz = "America/Toronto";
const atFmt = new Intl.DateTimeFormat("en-CA", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: tz });
const clockFmt = new Intl.DateTimeFormat("en-CA", { hour: "numeric", minute: "2-digit", timeZone: tz });
const plainIntFmt = new Intl.NumberFormat("en-CA", { maximumFractionDigits: 0 });
const moneyFmts = new Map<string, Intl.NumberFormat>();
const moneyFmt = (cur: string) => {
  let f = moneyFmts.get(cur);
  if (!f) {
    f = new Intl.NumberFormat("en-CA", { style: "currency", currency: cur, maximumFractionDigits: 0 });
    moneyFmts.set(cur, f);
  }
  return f;
};
function validDate(iso?: string | null): Date | null {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}
export const at = (iso?: string | null) => {
  const d = validDate(iso);
  if (!d) return "";
  try {
    return atFmt.format(d);
  } catch {
    return "";
  }
};
export const clock = (iso?: string | null) => {
  const d = validDate(iso);
  if (!d) return "";
  try {
    return clockFmt.format(d);
  } catch {
    return "";
  }
};
export const ago = (iso?: string | null) => {
  const d = validDate(iso);
  if (!d) return "";
  const m = Math.round((Date.now() - d.getTime()) / 60000);
  if (!Number.isFinite(m)) return "";
  if (m < 1) return "just now";
  if (m < 60) return `${m} min ago`;
  if (m < 60 * 24) return `${Math.round(m / 60)} h ago`;
  const days = Math.round(m / 1440);
  return days === 1 ? "yesterday" : `${days} days ago`;
};
export const money = (v: string | number, cur = "CAD") => {
  const n = Number(v);
  if (!Number.isFinite(n)) return String(v ?? "–");
  const code = typeof cur === "string" && /^[A-Z]{3}$/i.test(cur.trim()) ? cur.trim().toUpperCase() : "CAD";
  try {
    return moneyFmt(code).format(n);
  } catch {
    return `${plainIntFmt.format(n)}${cur ? ` ${cur}` : ""}`;
  }
};

const SYSTEMS: Record<string, string> = { public: "Portal", sage: "Sage", sageoe: "Sage", fm: "FileMaker", filemaker: "FileMaker", bc: "Business Central" };
const nice = (t: string) => { const w = t.replace(/^(app|ar|oe)_/, "").replace(/_/g, " "); return w[0].toUpperCase() + w.slice(1); };
/** A source handle as a person reads it: the system and the record. */
export function handleLabel(h: string): { system: string; label: string } {
  if (h.startsWith("sql://")) return { system: "Query", label: "Governed SQL read" };
  const api = /^api:\/\/([a-z]+)\.([a-z_]+)\/(.*?)(@|$)/.exec(h);
  if (api) {
    let id = "";
    try { id = String(Object.values(JSON.parse(decodeURIComponent(decodeURIComponent(api[3]))) as Record<string, string>)[0] ?? "").trim(); } catch { /* keep blank */ }
    return { system: SYSTEMS[api[1]] ?? nice(api[1]), label: `${nice(api[2])}${id ? ` ${id.slice(0, 14)}` : ""}` };
  }
  const bc = /^bc:\/\/[^/]+\/[^/]+\/([A-Za-z]+)\/([^/@]+)/.exec(h);
  if (bc) return { system: "Business Central", label: `${nice(bc[1].replace(/([a-z])([A-Z])/g, "$1 $2").toLowerCase()).replace(/s$/, "")} ${bc[2].slice(0, 8)}` };
  if (h.startsWith("graph-mail://")) return { system: "Mail", label: "Email" };
  if (h.startsWith("sharepoint://")) return { system: "SharePoint", label: "File" };
  if (/ record$/i.test(h)) return { system: h.replace(/ record$/i, ""), label: "Record" };
  if (/ file$/i.test(h)) return { system: h.replace(/ file$/i, ""), label: "File" };
  return { system: "Source", label: h.replace(/^[a-z-]+:\/\//, "").slice(0, 28) };
}

export const TOOLS: Record<string, string> = { "plx.sql": "Read with a governed query", "plx.legs": "Planned what to read", "plx.search": "Searched mail, Teams and files", "plx.open": "Opened records", "plx.read": "Read a source", "plx.prepare_write": "Prepared a change" };

/** Server wording a person should never see, said plainly. */
export function plain(m: string): string {
  if (/PLX_APPROVED_WRITES|approved writes|not opened to approved writes/i.test(m)) return "Sending is switched off on this copy of Workbench, so nothing was sent.";
  if (/PLX_ACTIONS_LIVE|actions? (are )?not live/i.test(m)) return "Actions are switched off on this copy of Workbench, so nothing was done.";
  if (/^(Failed to fetch|NetworkError)/i.test(m)) return "Workbench could not be reached. Check the connection and try again.";
  if (/\b(409|conflict)\b/i.test(m)) return "This changed since you opened it. Refresh and try again.";
  return m.replace(/\b[A-Z][A-Z0-9_]{6,}\b/g, "a server setting");
}
