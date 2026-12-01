"use client";

// Home as a set of modules a person arranges: which modules, in what order, how wide, and which
// metrics they watch. Each department starts from its own preset (picked from the work roles the
// server knows for the reader; the owner starts from the company-wide one), and anyone can add,
// remove, resize and reorder from there, then go back to their department's default. Metrics only
// ever come from the Insights list the server scopes to the reader, so a preset never shows a
// figure the person may not see. Kept per person (keyed by who is signed in) in this browser.
import { useCallback, useEffect, useMemo, useState } from "react";
import { takeHomePins } from "@/lib/home-pins";

export type Section = "decisions" | "holds" | "customers" | "waiting";
export type ModType = "ask" | "needs" | "today" | "pulse" | "kpi" | "late" | "assist" | "insight" | "assist-view" | "workflow";
export type Size = "s" | "m" | "l" | "xl";
export type Mod = { key: string; type: ModType; size: Size; sections?: Section[]; metrics?: string[]; insight?: string; cols?: number; h?: number; view?: Record<string, unknown>; workflow?: string; title?: string };
/** Columns each width preset spans on the 12-column grid; a dragged width overrides it. */
export const SPAN: Record<Size, number> = { s: 4, m: 6, l: 8, xl: 12 };
export type Preset = "exec" | "purchasing" | "quality" | "sales" | "production" | "finance";
export type Layout = { v: 2; preset: Preset; mods: Mod[]; density: "comfortable" | "compact"; holdsDecluttered?: boolean; customersDecluttered?: boolean; execCustomersDecluttered?: boolean };

export const SECTIONS: Section[] = ["decisions", "holds", "customers", "waiting"];
export const SECTION_LABEL: Record<Section, string> = { decisions: "Decisions", holds: "Quality holds", customers: "Customers ordering less", waiting: "Waiting on others" };
export const SIZES: Size[] = ["s", "m", "l", "xl"];
export const SIZE_LABEL: Record<Size, string> = { s: "Narrow", m: "Half", l: "Wide", xl: "Full" };

export const PRESETS: Preset[] = ["exec", "purchasing", "quality", "sales", "production", "finance"];
export const PRESET_LABEL: Record<Preset, string> = { exec: "Company-wide", purchasing: "Purchasing", quality: "Quality", sales: "Sales and service", production: "Production", finance: "Finance" };

/** What each module is, for the gallery and the edit chrome. */
export const MODULES: { type: ModType; title: string; about: string; sizes: Size[]; size: Size }[] = [
  { type: "ask", title: "Ask or hand off", about: "One line to ask a question or give Assist a job.", sizes: ["l", "xl"], size: "xl" },
  { type: "needs", title: "Needs you", about: "Decisions, customer shifts and waiting threads, worked in place.", sizes: ["m", "l", "xl"], size: "l" },
  { type: "today", title: "Today", about: "Your next meeting with its prep, and the rest of the day.", sizes: ["s", "m"], size: "s" },
  { type: "pulse", title: "Pulse", about: "The measures you watch, with their trend.", sizes: ["s", "m", "l", "xl"], size: "s" },
  { type: "late", title: "Late purchase orders", about: "Open POs past their date, latest first.", sizes: ["s", "m", "l"], size: "s" },
  { type: "assist", title: "Assist", about: "Work ready for your approval and what is running.", sizes: ["s", "m"], size: "s" },
];

export const NEEDS_ORDER: Record<Preset, Section[]> = {
  exec: ["decisions", "waiting"],
  purchasing: ["decisions", "waiting"],
  quality: ["holds", "decisions", "waiting"],
  sales: ["customers", "decisions", "waiting"],
  production: ["decisions", "waiting"],
  finance: ["decisions", "waiting"],
};

/** Preset metrics and lists by Insights id; any the reader may not see are dropped when shown. */
const PRESET_PULSE: Record<Preset, string[]> = {
  exec: ["measure_revenue", "measure_gross_margin", "measure_orders_booked", "measure_receivables_overdue_net"],
  purchasing: ["@late", "measure_purchases_ordered", "measure_purchase_orders_placed", "measure_payables_open"],
  quality: ["measure_batches_on_hold", "measure_batches_rejected", "measure_batch_reject_rate", "measure_complaints_count"],
  sales: ["measure_orders_booked", "measure_order_value_booked", "measure_late_orders", "measure_customers_invoiced"],
  production: ["measure_batches_produced", "measure_stock_on_hand", "measure_open_orders", "measure_late_orders"],
  finance: ["measure_revenue", "measure_gross_margin", "measure_receivables_overdue_net", "measure_payables_open"],
};
const PRESET_LIST: Record<Preset, string | null> = {
  exec: "customers_waiting",
  purchasing: "supplier_lead_time",
  quality: "complaints_latest",
  sales: "customers_lost",
  production: "stock_vs_open_orders",
  finance: "receivables_to_chase",
};

let seq = 0;
const k = (t: ModType) => `${t}-${Date.now().toString(36)}-${(seq++).toString(36)}`;

/** A department's starting Home. */
export function presetLayout(p: Preset): Layout {
  const pulse = PRESET_PULSE[p];
  const list = PRESET_LIST[p];
  const mods: Mod[] = [
    { key: "ask", type: "ask", size: "xl" },
    { key: "kpi-1", type: "kpi", size: "s", insight: pulse[0] },
    { key: "kpi-2", type: "kpi", size: "s", insight: pulse[1] },
    { key: "kpi-3", type: "kpi", size: "s", insight: pulse[2] },
    { key: "needs", type: "needs", size: "l", sections: NEEDS_ORDER[p] },
    { key: "today", type: "today", size: "s" },
    ...(p === "purchasing" || p === "exec" || p === "production" ? [{ key: "late", type: "late", size: "s" } as Mod] : []),
    { key: "assist", type: "assist", size: "s" },
    ...(list ? [{ key: "list", type: "insight", size: p === "exec" ? "l" : "l", insight: list } as Mod] : []),
    { key: "pulse", type: "pulse", size: "s", metrics: pulse.slice(3) },
  ];
  return { v: 2, preset: p, mods, density: "comfortable", holdsDecluttered: true, customersDecluttered: true, execCustomersDecluttered: true };
}

/** The preset a reader starts from, from their work roles on the team snapshot. */
export function presetFor(roles: string[] | undefined, owner: boolean | undefined): Preset {
  const r = (roles ?? []).map((x) => x.toLowerCase());
  const has = (re: RegExp) => r.some((x) => re.test(x));
  if (owner && r.length === 0) return "exec";
  if (has(/purchas|procure|buyer|supply|sourc/)) return "purchasing";
  if (has(/quality|qa|qc|regulat|lab\b|chemist|formulat|r\s*&\s*d|research/)) return "quality";
  if (has(/financ|accounting|accountant|controller|payable|receivable|billing/)) return "finance";
  if (has(/sales|customer|service|account\s+manag|commercial|marketing/)) return "sales";
  if (has(/production|operations|plant|manufactur|warehouse|shipping|receiving|logistics|inventory|maintenance|packag|compound|batch|planning|schedul|facility/)) return "production";
  return owner ? "exec" : "production";
}

const SIZE_OK = new Set<string>(SIZES);
const TYPE_OK = new Set<string>(["ask", "needs", "today", "pulse", "kpi", "late", "assist", "insight", "assist-view", "workflow"]);
const ID = /^@?[\w-]{1,80}$/;

function clean(raw: unknown, fallback: Layout): Layout {
  if (!raw || typeof raw !== "object" || (raw as Layout).v !== 2) return fallback;
  const o = raw as Partial<Layout>;
  const mods = (Array.isArray(o.mods) ? o.mods : [])
    .filter((m): m is Mod => !!m && typeof m === "object" && TYPE_OK.has((m as Mod).type) && SIZE_OK.has((m as Mod).size) && typeof (m as Mod).key === "string")
    .map((m) => ({
      key: m.key.slice(0, 80), type: m.type, size: m.size,
      ...(m.sections ? { sections: m.sections.filter((s) => SECTIONS.includes(s)) } : {}),
      ...(m.metrics ? { metrics: m.metrics.filter((x) => typeof x === "string" && ID.test(x)).slice(0, 12) } : {}),
      ...(m.insight && ID.test(m.insight) ? { insight: m.insight } : {}),
      ...(Number.isInteger(m.cols) && (m.cols as number) >= 2 && (m.cols as number) <= 12 ? { cols: m.cols } : {}),
      ...(Number.isFinite(m.h) && (m.h as number) >= 80 && (m.h as number) <= 1600 ? { h: Math.round(m.h as number) } : {}),
      ...(m.view && typeof m.view === "object" ? { view: m.view } : {}),
      ...(typeof m.workflow === "string" && m.workflow.length < 120 ? { workflow: m.workflow } : {}),
      ...(typeof m.title === "string" ? { title: m.title.slice(0, 160) } : {}),
    }))
    .slice(0, 40);
  const preset = PRESETS.includes(o.preset as Preset) ? (o.preset as Preset) : fallback.preset;
  const holdsDecluttered = o.holdsDecluttered === true;
  const customersDecluttered = o.customersDecluttered === true;
  const execCustomersDecluttered = o.execCustomersDecluttered === true;
  const noCustomersByDefault = preset === "purchasing" || preset === "quality" || preset === "production";
  const dropExecFinanceCustomers = !execCustomersDecluttered && (preset === "exec" || preset === "finance");
  let migratedMods =
    !holdsDecluttered && preset !== "quality"
      ? mods.map((m) =>
          m.type === "needs" && m.sections && m.sections.length > 1 && m.sections.includes("holds")
            ? { ...m, sections: m.sections.filter((s) => s !== "holds") }
            : m,
        )
      : mods;
  if ((!customersDecluttered && noCustomersByDefault) || dropExecFinanceCustomers) {
    migratedMods = migratedMods.map((m) =>
      m.type === "needs" && m.sections && m.sections.length > 1 && m.sections.includes("customers")
        ? { ...m, sections: m.sections.filter((s) => s !== "customers") }
        : m,
    );
  }
  return { v: 2, preset, mods: migratedMods, density: o.density === "compact" ? "compact" : "comfortable", holdsDecluttered: true, customersDecluttered: true, execCustomersDecluttered: true };
}

export function useHomeLayout(who: string, start: Preset) {
  const key = `workbench.home.v2:${who || "me"}`;
  const fallback = useMemo(() => presetLayout(start), [start]);
  const [l, setL] = useState<Layout>(fallback);
  const [ready, setReady] = useState(false);
  useEffect(() => {
    if (!who) return;
    let base = fallback;
    try { const s = localStorage.getItem(key); base = s ? clean(JSON.parse(s), fallback) : fallback; } catch { base = fallback; }
    // pins made elsewhere in the app (Ask, Insights, Assist) join the layout, newest at the end
    const pins = takeHomePins();
    if (pins.length) {
      base = { ...base, mods: [...base.mods, ...pins.map((p, i) => ({ key: `pin-${Date.now().toString(36)}-${i}`, type: p.type, size: (p.type === "kpi" ? "s" : "m") as Size, ...(p.insight ? { insight: p.insight } : {}), ...(p.view ? { view: p.view } : {}), ...(p.workflow ? { workflow: p.workflow } : {}), title: p.title }))] };
      try { localStorage.setItem(key, JSON.stringify(base)); } catch { /* kept for this visit */ }
    }
    setL(base);
    setReady(true);
  }, [key, who, fallback]);
  const save = useCallback((next: Layout) => { setL(next); try { localStorage.setItem(key, JSON.stringify(next)); } catch { /* not kept */ } }, [key]);
  const edit = (f: (mods: Mod[]) => Mod[]) => save({ ...l, mods: f(l.mods) });
  return {
    l, ready,
    add: (m: Omit<Mod, "key">) => edit((ms) => [...ms, { ...m, key: k(m.type) }]),
    remove: (key: string) => edit((ms) => ms.filter((m) => m.key !== key)),
    resize: (key: string, size: Size) => edit((ms) => ms.map((m) => (m.key === key ? { ...m, size, cols: undefined } : m))),
    /** A dragged size: any number of columns, and a height in px (or back to fitting its content). */
    shape: (key: string, cols: number, h: number | undefined) => edit((ms) => ms.map((m) => (m.key === key ? { ...m, cols, h } : m))),
    update: (key: string, patch: Partial<Mod>) => edit((ms) => ms.map((m) => (m.key === key ? { ...m, ...patch, key } : m))),
    move: (key: string, d: -1 | 1) => edit((ms) => { const o = [...ms]; const i = o.findIndex((m) => m.key === key), j = i + d; if (i < 0 || j < 0 || j >= o.length) return o; [o[i], o[j]] = [o[j], o[i]]; return o; }),
    place: (key: string, before: string) => edit((ms) => { if (key === before) return ms; const m = ms.find((x) => x.key === key); if (!m) return ms; const rest = ms.filter((x) => x.key !== key); const i = rest.findIndex((x) => x.key === before); rest.splice(i < 0 ? rest.length : i, 0, m); return rest; }),
    density: (d: Layout["density"]) => save({ ...l, density: d }),
    usePreset: (p: Preset) => save(presetLayout(p)),
    reset: () => save(presetLayout(l.preset)),
  };
}
