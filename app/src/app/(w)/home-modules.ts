"use client";

// Home as a set of modules a person arranges: which modules, in what order, how wide, and which
// metrics they watch. Each department starts from its own preset (picked from the work roles the
// server knows for the reader; the owner starts from the company-wide one), and anyone can add,
// remove, resize and reorder from there, then go back to their department's default. Metrics only
// ever come from the Insights list the server scopes to the reader, so a preset never shows a
// figure the person may not see. Kept per person (keyed by who is signed in) in this browser.
import { useCallback, useEffect, useMemo, useState } from "react";
import { takeHomePins } from "@/lib/home-pins";
import { cleanLeadingHandle, decodeEscapes, formatPersonName, typeLabel } from "@/lib/format";
import { stripPreparedLead } from "../_core/data";
import type { HomeNeedItem, InsightInfo, InsightResult } from "@/lib/types";

export type Section = "decisions" | "holds" | "customers" | "waiting" | "other";
export type ModType = "ask" | "needs" | "today" | "pulse" | "kpi" | "late" | "assist" | "insight" | "assist-view" | "workflow";
export type Size = "s" | "m" | "l" | "xl";
export type Mod = { key: string; type: ModType; size: Size; sections?: Section[]; metrics?: string[]; insight?: string; cols?: number; h?: number; view?: Record<string, unknown>; workflow?: string; title?: string };
/** Columns each width preset spans on the 12-column grid; a dragged width overrides it. */
export const SPAN: Record<Size, number> = { s: 4, m: 6, l: 8, xl: 12 };
export type Preset = "exec" | "purchasing" | "quality" | "sales" | "production" | "finance";
export type Layout = { v: 2; preset: Preset; mods: Mod[]; density: "comfortable" | "compact"; holdsDecluttered?: boolean; customersDecluttered?: boolean; execCustomersDecluttered?: boolean; pricingSplit?: boolean; asksOnly?: boolean; pricingBack?: boolean; waitingBack?: boolean; quietBuyerCleaned?: boolean; execGridBalanced?: boolean; execListsPaired?: boolean };

// 12-01 walk: "Decisions" held 72 pricing alerts under 5 people asks; pricing alerts are their own section
export const SECTIONS: Section[] = ["decisions", "holds", "customers", "waiting", "other"];
export const SECTION_LABEL: Record<Section, string> = { decisions: "Decisions", holds: "Quality holds", customers: "Customers ordering less", waiting: "Waiting on others", other: "Late orders and other alerts" };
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

/** The sections a Needs-you card lists, in order: the ones it chose first, then every other, so a
 *  current item is never hidden by a layout choice. A card made for one section lists only that. */
export function needsOrder(chosen: Section[] | undefined): Section[] {
  const picked = chosen ?? SECTIONS;
  return picked.length === 1 ? picked : [...picked, ...SECTIONS.filter((s) => !picked.includes(s))];
}

// Needs you: what people ask of the reader. Pricing alerts are not asks (owner 12-02): they stay
// in Insights alerts, not here.
export const NEEDS_ORDER: Record<Preset, Section[]> = {
  exec: ["decisions", "waiting"],
  purchasing: ["decisions", "waiting"],
  quality: ["holds", "decisions", "waiting"],
  sales: ["decisions", "waiting", "customers"],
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
  // the company-wide desk lists what is overdue, and beside it who waits on us
  // ("Customers waiting on us", read from each message's model reading: an ask, not "no reply")
  exec: "receivables_to_chase",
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
    ...(p === "exec" ? [{ key: "pulse", type: "pulse", size: "s", metrics: pulse.slice(3) } as Mod] : []),
    ...(list ? [{ key: "list", type: "insight", size: p === "exec" ? "m" : "l", insight: list } as Mod] : []),
    // owner 12-02: the company-wide Home shows who waits on us beside what is overdue (6 + 6 = 12 cols, zero blank chasm)
    ...(p === "exec" ? [{ key: "list-waiting", type: "insight", size: "m", insight: "customers_waiting" } as Mod] : []),
    ...(p !== "exec" ? [{ key: "pulse", type: "pulse", size: "s", metrics: pulse.slice(3) } as Mod] : []),
  ];
  return { v: 2, preset: p, mods, density: "comfortable", holdsDecluttered: true, customersDecluttered: true, execCustomersDecluttered: true, pricingSplit: true, asksOnly: true, pricingBack: true, waitingBack: true, quietBuyerCleaned: true, execGridBalanced: true, execListsPaired: true };
}

/** Whether a measure tile id represents a multi-row breakdown table rather than a single scalar
 *  or by-month KPI figure (e.g. grouped custom-SQL measures lacking a scalar `value` column). */
export function isNonScalarMeasure(
  id: string | undefined | null,
  measures?: readonly { id: string; sql?: string | null }[],
): boolean {
  if (!id || !id.startsWith("measure_")) return false;
  const bare = id.slice("measure_".length);
  if (measures && measures.length > 0) {
    const info = measures.find((m) => m.id === bare);
    if (info?.sql) {
      // Standard scalar & by-month catalogue measures project `AS value`; custom grouped
      // breakdowns (e.g. count & value by supplier, per-person queues) project entity columns.
      if (!/\bAS\s+value\b/i.test(info.sql)) return true;
      // Breakdown tiles (e.g. ledger_posted by account) group by a non-time, non-currency entity.
      if (/\bGROUP\s+BY\s+account\b/i.test(info.sql)) return true;
    }
  }
  return /_by_(?:supplier|person|customer|account|item|product|department|vendor)$/i.test(bare);
}

/** Bounded backoff delays (1.5s -> 3s -> 5s -> 8s -> 10s -> 12s, ~40s total) when retrying an HTTP 425 `insight_filling` tile. */
export const FILLING_RETRY_DELAYS_MS = [1500, 3000, 5000, 8000, 10000, 12000] as const;
export const FILLING_MAX_RETRIES = 7;

export function fillingRetryDelay(attempt: number): number {
  const idx = Math.max(0, Math.min(attempt, FILLING_RETRY_DELAYS_MS.length - 1));
  return FILLING_RETRY_DELAYS_MS[idx];
}

export const KPI_SLOT_FALLBACK: Readonly<Record<string, readonly string[]>> = {
  "kpi-1": ["measure_invoices_issued", "measure_orders_booked", "measure_open_orders", "measure_batches_produced", "measure_late_orders"],
  "kpi-2": ["measure_open_orders", "measure_late_orders", "measure_purchase_orders_placed", "measure_batches_produced", "measure_stock_on_hand"],
  "kpi-3": ["measure_orders_booked", "measure_invoices_issued", "measure_purchase_orders_placed", "measure_batches_on_hold", "measure_open_orders"],
};

const DEFAULT_KPI_FALLBACK: readonly string[] = [
  "measure_open_orders",
  "measure_late_orders",
  "measure_invoices_issued",
  "measure_orders_booked",
  "measure_purchase_orders_placed",
  "measure_batches_produced",
  "measure_stock_on_hand",
];

/** Pick a distinct readable scalar fallback measure for a redacted or non-scalar Home KPI slot,
 *  strictly excluding the slot's own id and every sibling KPI id already shown across the row. */
export function pickKpiFallbackId(
  slotKey: string,
  currentId: string | undefined,
  siblingIds: Iterable<string>,
  catalog: readonly { id: string }[],
  measures?: readonly { id: string; sql?: string | null }[],
): string | undefined {
  const taken = new Set<string>();
  if (currentId) taken.add(currentId);
  for (const s of siblingIds) {
    if (!s) continue;
    taken.add(s);
    // `@late` renders the live Late purchase orders card; never duplicate it with measure_late_purchase_orders.
    if (s === "@late") taken.add("measure_late_purchase_orders");
    if (s === "measure_late_purchase_orders") taken.add("@late");
  }
  const catalogIds = new Set(catalog.map((c) => c.id));
  const eligible = (id: string) =>
    !taken.has(id) &&
    catalogIds.has(id) &&
    !isNonScalarMeasure(id, measures);

  const preferred = KPI_SLOT_FALLBACK[slotKey] ?? DEFAULT_KPI_FALLBACK;
  const hit = preferred.find(eligible);
  if (hit) return hit;

  // Fall back to any other distinct scalar measure in the viewer's catalog rather than duplicating.
  for (const item of catalog) {
    if (item.id.startsWith("measure_") && eligible(item.id)) return item.id;
  }
  return undefined;
}

/** Format a scalar Home KPI or Pulse number cleanly: currency with optional explicit `CA$`,
 *  percentage/share measures with `%`, and plain numbers with Canadian locale grouping. */
export function formatHomeMetric(
  v: number,
  cur: string | null,
  explicitCad: boolean,
  isPercent: boolean,
  moneyFn: (n: number, c: string) => string,
): string {
  if (!cur) {
    const num = new Intl.NumberFormat("en-CA", { maximumFractionDigits: Math.abs(v) < 10 ? 1 : 0 }).format(v);
    return isPercent ? `${num}%` : num;
  }
  const out = moneyFn(v, cur);
  if (explicitCad && cur.trim().toUpperCase() === "CAD" && /^-?\$/.test(out)) {
    return out.replace(/^(-?)\$/, "$1CA$");
  }
  return out;
}

/** The start of a person's Home (the server's ``home`` on the Insights list,
 * operator_api/tile_insights.py): for the work basis the cards are the person's own tiles, in the
 * server's order (three cards, the rest in the pulse), with Needs you holding what people ask of
 * them; a person with no tiles gets no cards (owner 12-09: nothing preloaded). Null when the
 * server gives no work basis: the org-chart start stands, as before. */
export function fitLayout(
  fit: { basis: string; measures?: string[] | null } | null | undefined,
  fallback: Preset,
  measures?: readonly { id: string; sql?: string | null }[],
): Layout | null {
  if (!fit) return null;
  if (fit.basis === "company") {
    // the 12-08 company desk in its places (late purchase orders, the lists, Needs you, Today,
    // Assist); its metric cards are the person's own tiles, in order (none: no card)
    const exec = presetLayout("exec");
    const own = (fit.measures ?? []).filter((id) => !isNonScalarMeasure(id, measures));
    let k = 0;
    const mods: Mod[] = [];
    for (const m of exec.mods) {
      if (m.type === "kpi") {
        const id = own[k++];
        if (id) mods.push({ ...m, insight: id });
        continue;
      }
      if (m.type === "pulse") {
        const rest = own.slice(3);
        if (rest.length > 0) mods.push({ ...m, metrics: rest });
        continue;
      }
      mods.push(m);
    }
    return { ...exec, mods };
  }
  const cards = (fit.basis === "work" ? (fit.measures ?? []) : []).filter((id) => !isNonScalarMeasure(id, measures));
  if (cards.length === 0 && fit.basis !== "work") return null;
  const base = presetLayout(fallback);
  const mods: Mod[] = [
    { key: "ask", type: "ask", size: "xl" },
    ...cards.slice(0, 3).map((id, i): Mod => ({ key: `kpi-${i + 1}`, type: "kpi", size: "s", insight: id })),
    { key: "needs", type: "needs", size: "l", sections: ["decisions", "waiting"] },
    { key: "today", type: "today", size: "s" },
    { key: "assist", type: "assist", size: "s" },
    ...(cards.length > 3 ? [{ key: "pulse", type: "pulse", size: "s", metrics: cards.slice(3) } as Mod] : []),
  ];
  return { ...base, mods };
}

export interface PresetReaderAccess {
  accessLabel?: string | null;
  teamLeader?: boolean;
  canReadFinance?: boolean;
  fullRead?: boolean;
}

/** The preset a reader starts from, from their work roles and access grants on the team snapshot. */
export function presetFor(
  roles: string[] | undefined,
  owner: boolean | undefined,
  access?: PresetReaderAccess,
): Preset {
  const r = (roles ?? []).map((x) => x.toLowerCase());
  const has = (re: RegExp) => r.some((x) => re.test(x));
  const hasExecAccess = Boolean(
    owner ||
      access?.fullRead ||
      access?.canReadFinance ||
      access?.teamLeader ||
      (access?.accessLabel && /full[- ]?read/i.test(access.accessLabel)),
  );
  if (hasExecAccess && r.length === 0) return "exec";
  if (has(/\b(ceo|cfo|coo|chief|president|executive|exec|founder|vp|vice\s+president|managing\s+director|general\s+manager|full[_\s-]?read)\b/)) return "exec";
  if (has(/purchas|procure|buyer|supply|sourc/)) return "purchasing";
  if (has(/quality|qa|qc|regulat|lab\b|chemist|formulat|r\s*&\s*d|research/)) return "quality";
  if (has(/financ|accounting|accountant|controller|payable|receivable|billing/)) return "finance";
  if (has(/sales|customer|service|account\s+manag|commercial|marketing/)) return "sales";
  if (has(/production|operations|plant|manufactur|warehouse|shipping|receiving|logistics|inventory|maintenance|packag|compound|batch|planning|schedul|facility/)) return "production";
  return hasExecAccess ? "exec" : "production";
}

/** Build the Home modules shown during View-As from the viewed person's server-scoped Insights catalog.
 *  When the viewed person has executive/finance metrics (e.g. CEO / full-read / finance leadership),
 *  they receive the executive KPI strip and lists; otherwise infer their department preset from the
 *  server's role-ordered catalog and include only metrics their catalog permits. */
export function viewAsHomeMods(catalog: readonly { id: string }[], fallbackMods: readonly Mod[]): Mod[] {
  const ids = new Set(catalog.map((c) => c.id));
  const hasExecKpis = ids.has("measure_revenue") || ids.has("measure_gross_margin");
  const topId = catalog[0]?.id ?? "";
  let sourceMods: readonly Mod[] = fallbackMods;
  if (hasExecKpis) {
    sourceMods = presetLayout("exec").mods;
  } else if (topId === "supplier_lead_time") {
    sourceMods = presetLayout("purchasing").mods;
  } else if (topId === "stock_vs_open_orders") {
    sourceMods = presetLayout("production").mods;
  } else if (
    topId === "complaints_latest" ||
    topId === "feedback_topics" ||
    (topId === "approvals_waiting" && !ids.has("supplier_lead_time"))
  ) {
    sourceMods = presetLayout("quality").mods;
  } else if (topId === "customers_waiting" || topId === "customer_mail") {
    sourceMods = presetLayout("sales").mods;
  }
  const out: Mod[] = [];
  for (const m of sourceMods) {
    if (m.type === "kpi" || m.type === "insight") {
      if (m.insight === "@late") {
        out.push(m);
      } else if (m.insight && ids.has(m.insight)) {
        out.push(m);
      }
      continue;
    }
    if (m.type === "pulse") {
      const kept = (m.metrics ?? []).filter((id) => id === "@late" || ids.has(id));
      if (kept.length > 0) out.push({ ...m, metrics: kept });
      continue;
    }
    out.push(m);
  }
  return out;
}


const SIZE_OK = new Set<string>(SIZES);
const TYPE_OK = new Set<string>(["ask", "needs", "today", "pulse", "kpi", "late", "assist", "insight", "assist-view", "workflow"]);
const ID = /^@?[\w-]{1,80}$/;

export function clean(raw: unknown, fallback: Layout): Layout {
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
  // a layout saved while Pricing to review was a section drops it: pricing alerts are Insights
  // alerts, not asks; any section this build does not know is dropped the same way
  migratedMods = migratedMods.map((m) => {
    if (m.type !== "needs" || !m.sections) return m;
    const keep = m.sections.filter((s) => (SECTIONS as string[]).includes(s));
    return keep.length === m.sections.length ? m : { ...m, sections: keep.length ? keep : ["decisions"] };
  });
  // 12-02 pilot: a layout saved before Needs you held asks only swaps the company "Customers
  // waiting" list once (the reader's own replies owed are in Needs you); adding it back afterwards sticks
  if (o.asksOnly !== true) {
    migratedMods = migratedMods
      .map((m) => (m.type === "insight" && m.insight === "customers_waiting" && preset === "exec"
        ? { ...m, insight: "receivables_to_chase" }
        : m));
  }
  // owner 12-02: "Customers waiting on us" (made true) is back beside Receivables to chase on a
  // company-wide layout that lost it, once; removing it afterwards sticks
  if (o.waitingBack !== true && preset === "exec" && !migratedMods.some((m) => m.type === "insight" && m.insight === "customers_waiting")) {
    const at = migratedMods.findIndex((m) => m.type === "insight" && m.insight === "receivables_to_chase");
    const mod: Mod = { key: "list-waiting", type: "insight", size: "m", insight: "customers_waiting" };
    migratedMods = at >= 0 ? [...migratedMods.slice(0, at + 1), mod, ...migratedMods.slice(at + 1)] : [...migratedMods, mod];
  }
  // Purchasing buyers focus on supplier/PO lists rather than customer churn; swap a saved
  // customers_lost module to supplier_lead_time once on purchasing presets (manual re-add sticks)
  if (o.quietBuyerCleaned !== true && preset === "purchasing") {
    const hasSupplier = migratedMods.some((m) => m.type === "insight" && m.insight === "supplier_lead_time");
    migratedMods = migratedMods
      .map((m) => (m.type === "insight" && m.insight === "customers_lost"
        ? (hasSupplier ? null : { ...m, insight: "supplier_lead_time" })
        : m))
      .filter((m): m is Mod => m !== null);
  }
  // Balance the 12-column exec desk so late + assist + pulse fill one 4+4+4 row and
  // receivables_to_chase + customers_waiting sit cleanly 6+6 across the full width (no right chasm).
  if (o.execGridBalanced !== true && preset === "exec") {
    const pulseIdx = migratedMods.findIndex((m) => m.type === "pulse" && m.size === "s");
    const firstListIdx = migratedMods.findIndex(
      (m) => m.type === "insight" && (m.insight === "receivables_to_chase" || m.insight === "customers_waiting"),
    );
    if (pulseIdx > firstListIdx && firstListIdx >= 0) {
      const pulseMod = migratedMods[pulseIdx];
      const without = migratedMods.filter((_, idx) => idx !== pulseIdx);
      const insertAt = without.findIndex(
        (m) => m.type === "insight" && (m.insight === "receivables_to_chase" || m.insight === "customers_waiting"),
      );
      if (insertAt >= 0) {
        migratedMods = [...without.slice(0, insertAt), pulseMod, ...without.slice(insertAt)];
      }
    }
  }
  // Ensure paired exec bottom lists (Overdue receivables + Customers waiting) both sit at 6 cols (m)
  // when neither was manually dragged to a custom column count, so legacy size:"l" saves pair 6+6 cleanly.
  if (o.execListsPaired !== true && preset === "exec") {
    const hasRec = migratedMods.some((m) => m.type === "insight" && m.insight === "receivables_to_chase");
    const hasWait = migratedMods.some((m) => m.type === "insight" && m.insight === "customers_waiting");
    if (hasRec && hasWait) {
      migratedMods = migratedMods.map((m) =>
        m.type === "insight" &&
        (m.insight === "receivables_to_chase" || m.insight === "customers_waiting") &&
        !m.cols &&
        m.size !== "m"
          ? { ...m, size: "m" }
          : m,
      );
    }
  }
  return { v: 2, preset, mods: migratedMods, density: o.density === "compact" ? "compact" : "comfortable", holdsDecluttered: true, customersDecluttered: true, execCustomersDecluttered: true, pricingSplit: true, asksOnly: true, pricingBack: true, waitingBack: true, quietBuyerCleaned: true, execGridBalanced: true, execListsPaired: true };
}

export function useHomeLayout(who: string, start: Preset, fitted?: Layout | null) {
  const key = `workbench.home.v2:${who || "me"}`;
  // the person's own saved arrangement wins; without one, the start learned from their work
  // (``fitLayout``), else their org-chart department's
  const fallback = useMemo(() => fitted ?? presetLayout(start), [fitted, start]);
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
    /** Back to the start: the one learned from their work when there is one. */
    reset: () => save(fitted ?? presetLayout(l.preset)),
  };
}

/** A change shown on a KPI card: the percent, the currency it is for (when the card holds more than
 * one) and what it compares with. 12-01 walk: "+29%" was the CAD change only while USD fell 29%. */
export type KpiDelta = { pct: number; cur: string | null; vs: string };

/** Each currency's change on a KPI card against the month before, said with what it compares to. A
 * card with one currency shows one change; with more, one per currency (never one currency's change
 * standing for the whole card). A month still running shows none. */
export function kpiDeltas(f: { currency: string | null; running: boolean; delta: number | null; prev: { period: string; value: number } | null; others: { currency: string; value: number; prev?: { period: string; value: number } | null }[] }): KpiDelta[] {
  if (f.running || f.delta == null || !f.prev) return [];
  const multi = f.others.length > 0;
  const vs = `vs ${f.prev.period}`;
  const out: KpiDelta[] = [{ pct: f.delta, cur: multi ? (f.currency ?? "").toUpperCase() || null : null, vs }];
  for (const o of f.others) {
    if (!o.prev || !o.prev.value) continue;
    out.push({ pct: ((o.value - o.prev.value) / Math.abs(o.prev.value)) * 100, cur: (o.currency ?? "").toUpperCase() || null, vs: `vs ${o.prev.period}` });
  }
  return out;
}

/** A KPI card's change in plain words, the comparison it makes said with it: "Down 4% on
 * October"; one change per currency when the card holds more than one ("CAD up 29%, USD down
 * 29% on October"). null when the card shows no change (a month still running, no month before). */
export function kpiCompareText(deltas: readonly KpiDelta[]): string | null {
  const shown = deltas.filter((d) => Number.isFinite(d.pct));
  if (shown.length === 0) return null;
  const word = (pct: number) => {
    const r = Math.round(pct);
    return r === 0 ? "no change" : `${r > 0 ? "up" : "down"} ${Math.abs(r)}%`;
  };
  const on = (d: KpiDelta) => d.vs.replace(/^vs\s+/i, "");
  const sameBase = shown.every((d) => d.vs === shown[0].vs);
  const text = sameBase
    ? `${shown.map((d) => `${d.cur ? `${d.cur} ` : ""}${word(d.pct)}`).join(", ")} on ${on(shown[0])}`
    : shown.map((d) => `${d.cur ? `${d.cur} ` : ""}${word(d.pct)} on ${on(d)}`).join(", ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The direction a KPI card's comparison is drawn in: one change only (a card with a change per
 * currency that disagree is drawn neutral, never in one currency's colour). */
export function kpiCompareTone(deltas: readonly KpiDelta[]): "up" | "down" | "flat" {
  const signs = new Set(deltas.filter((d) => Number.isFinite(d.pct)).map((d) => Math.sign(Math.round(d.pct))));
  if (signs.size !== 1) return "flat";
  const [only] = [...signs];
  return only > 0 ? "up" : only < 0 ? "down" : "flat";
}

/** One month's figure from a by-month (and by-currency) measure, as a Home card shows it. */
export type MonthFigure = {
  /** the month shown ("2026-11-01"), its value in the main (largest) currency */
  month: string; currency: string; value: number;
  /** true only when no finished month is held: the card then says "so far" */
  running: boolean;
  prev: { month: string; value: number } | null;
  series: number[];
  /** the other currencies, for the SAME month (and the same month before) */
  others: { currency: string; value: number; prev: { month: string; value: number } | null }[];
  /** the month still running, when the card shows the finished month before it */
  sofar: { month: string; parts: { currency: string; value: number }[] } | null;
};

/** The month a by-month card shows, the same for every currency on it (12-02 Home walk: the CAD
 * figure was November while the USD figure beside it was the 1 day of December, "USD −96%").
 * The latest month any currency holds; while that month is still running and a finished month
 * comes before it, the finished month is shown with its change, and the running month is said
 * as "so far" beside it. A currency with nothing in a month it lacks rows for had none that
 * month (0): the rows are sums by month. ``running``: the month (YYYY-MM-01) still under way. */
export function monthFigure(points: { currency: string; month: string; value: number }[], runningMonth: string): MonthFigure | null {
  const months = [...new Set(points.map((p) => p.month))].sort();
  if (months.length === 0) return null;
  const at = new Map<string, Map<string, number>>();
  for (const p of points) {
    const m = at.get(p.currency) ?? new Map<string, number>();
    m.set(p.month, (m.get(p.month) ?? 0) + p.value);
    at.set(p.currency, m);
  }
  const latest = months[months.length - 1];
  const latestRunning = latest.slice(0, 7) === runningMonth.slice(0, 7);
  const shown = latestRunning && months.length > 1 ? months[months.length - 2] : latest;
  const before = months[months.indexOf(shown) - 1] ?? null;
  const val = (cur: string, month: string) => at.get(cur)?.get(month) ?? 0;
  const ranked = [...at.keys()].sort((a, b) => Math.abs(val(b, shown)) - Math.abs(val(a, shown)) || a.localeCompare(b));
  const main = ranked[0];
  const upTo = months.slice(0, months.indexOf(shown) + 1).slice(-12);
  return {
    month: shown, currency: main, value: val(main, shown),
    running: latestRunning && shown === latest,
    prev: before ? { month: before, value: val(main, before) } : null,
    series: upTo.map((m) => val(main, m)),
    others: ranked.slice(1).map((c) => ({ currency: c, value: val(c, shown), prev: before ? { month: before, value: val(c, before) } : null })),
    sofar: shown !== latest ? { month: latest, parts: ranked.map((c) => ({ currency: c, value: val(c, latest) })) } : null,
  };
}

/** Whether a string is safe as a friendly path segment (/customer/<ref>, /supplier/<ref>):
 *  matches `friendlyRef` in friendly-record.tsx so clicking a row never 404s on a slash. */
// eslint-disable-next-line no-control-regex
const SAFE_FRIENDLY_REF = /^[^:/\\\u0000-\u001f\u007f]{1,100}$/;

/** Destination URL when clicking a row in a Home InsightList (e.g. Customers waiting on us,
 *  Overdue receivables, Supplier lead time). Customer and supplier rows open their record page
 *  directly (/account?kind=... or /customer/<code>); other lists fall back to Ask. */
/** The "Customers waiting on us" panel's line for the conversations whose reply status cannot be
 *  known (``customers_reply_unknown``): how many, and the reason its rows carry. Null when none. */
export function replyUnknownNote(
  cols: readonly string[],
  rows: readonly (readonly unknown[])[],
): { count: number; reason: string; text: string } | null {
  const n = cols.indexOf("threads_reply_unknown");
  const why = cols.indexOf("reason");
  if (n < 0) return null;
  const count = rows.reduce((t, r) => t + (Number.isFinite(Number(r[n])) ? Number(r[n]) : 0), 0);
  if (count <= 0) return null;
  const reason = why >= 0 ? String(rows.find((r) => r[why] != null)?.[why] ?? "").trim() : "";
  const noun = count === 1 ? "conversation" : "conversations";
  return { count, reason, text: `${count} more ${noun} not counted: reply unknown${reason ? ` (${reason})` : ""}` };
}

export function insightRowHref(
  cols: readonly string[],
  row: readonly unknown[],
  headCol: string,
  headValue: unknown,
  displayTitle: string,
): string {
  const cell = (name: string): string => {
    const idx = cols.indexOf(name);
    if (idx < 0) return "";
    const v = row[idx];
    return v == null ? "" : String(v).trim();
  };
  const label = headValue == null ? "" : String(headValue).trim();
  const key = headCol.trim().toLowerCase();
  if (key === "customer" || key === "customer_name") {
    const chain = cell("customer_chain") || cell("chain");
    if (chain && label && chain.toLowerCase() === label.toLowerCase()) {
      return `/account?kind=chain&chain=${encodeURIComponent(chain)}`;
    }
    const handle = cell("customer_handle") || cell("handle");
    if (handle && handle.includes("://")) {
      return `/account?kind=customer&h=${encodeURIComponent(handle)}`;
    }
    const code = cell("customer_code");
    if (code && SAFE_FRIENDLY_REF.test(code)) {
      return `/customer/${encodeURIComponent(code)}`;
    }
    if (label && SAFE_FRIENDLY_REF.test(label)) {
      return `/customer/${encodeURIComponent(label)}`;
    }
  } else if (key === "supplier" || key === "supplier_name" || key === "vendor" || key === "vendor_name") {
    const handle = cell("supplier_handle") || cell("vendor_handle") || cell("handle");
    if (handle && handle.includes("://")) {
      return `/account?kind=supplier&h=${encodeURIComponent(handle)}`;
    }
    const code = cell("supplier_code") || cell("vendor_code");
    if (code && SAFE_FRIENDLY_REF.test(code)) {
      return `/supplier/${encodeURIComponent(code)}`;
    }
    if (label && SAFE_FRIENDLY_REF.test(label)) {
      return `/supplier/${encodeURIComponent(label)}`;
    }
  }
  return `/ask?q=${encodeURIComponent(`In "${displayTitle}", show me everything behind ${label}: what is open, how long, and what to do next.`)}`;
}

const parseListNum = (v: unknown): number | null => {
  if (typeof v === "number") return Number.isFinite(v) ? v : null;
  if (typeof v !== "string") return null;
  const s = v.replace(/[,$%\s]/g, "");
  if (!s) return null;
  const n = Number(s);
  return Number.isFinite(n) ? n : null;
};

/** Pick the columns shown in a Home insight list card: label column first, then primary
 *  chart-y metrics (skipping all-null masked columns) before secondary numeric/date columns. */
export function pickInsightListColumns(
  cols: readonly string[],
  rows: readonly (readonly unknown[])[],
  chartY: readonly string[] | null | undefined,
  maxExtra: number,
): { c: string; j: number }[] {
  const sample = rows.slice(0, 8);
  const hasValue = (j: number) => sample.some((row) => row[j] != null && String(row[j]).trim() !== "");
  const isNum = (j: number) => hasValue(j) && sample.every((row) => row[j] == null || String(row[j]).trim() === "" || parseListNum(row[j]) != null);
  const isDate = (j: number) => rows.slice(0, 5).some((row) => /^\d{4}-\d{2}-\d{2}/.test(String(row[j] ?? "")));
  const keep = cols
    .map((c, j) => ({ c, j }))
    .filter(({ c }) => !/(^|_)(id|code|handle|chain|email|phone|row_count|unread_cells|currency)$/.test(c));
  const head = keep[0];
  if (!head) return [];
  const ySet = new Set((chartY ?? []).map((x) => x.trim()).filter(Boolean));
  const eligible = keep.slice(1).filter(({ j }) => isNum(j) || isDate(j));
  const primary = eligible.filter(({ c }) => ySet.has(c));
  const secondary = eligible.filter(({ c }) => !ySet.has(c));
  return [head, ...primary, ...secondary].slice(0, 1 + Math.max(0, maxExtra));
}

/** Ensure "Customers gone quiet" rows on Home rank by revenue impact descending (matching
 *  the Insights tile), falling back to invoice frequency and recency when revenue is masked. */
export function orderInsightListRows<T extends readonly unknown[]>(
  insightId: string | undefined,
  cols: readonly string[],
  rows: readonly T[],
): T[] {
  if (insightId !== "customers_lost" || rows.length < 2) return [...rows];
  const revIdx = cols.indexOf("revenue_in_the_year_before");
  const daysIdx = cols.indexOf("invoice_days");
  const lastIdx = cols.indexOf("last_invoiced");
  const custIdx = cols.indexOf("customer");
  return [...rows].sort((a, b) => {
    if (revIdx >= 0) {
      const ra = parseListNum(a[revIdx]);
      const rb = parseListNum(b[revIdx]);
      if (ra != null && rb != null && ra !== rb) return rb - ra;
      if (ra != null && rb == null) return -1;
      if (ra == null && rb != null) return 1;
    }
    if (daysIdx >= 0) {
      const da = parseListNum(a[daysIdx]);
      const db = parseListNum(b[daysIdx]);
      if (da != null && db != null && da !== db) return db - da;
    }
    if (lastIdx >= 0) {
      const la = String(a[lastIdx] ?? "");
      const lb = String(b[lastIdx] ?? "");
      if (la !== lb) return lb.localeCompare(la);
    }
    if (custIdx >= 0) {
      return String(a[custIdx] ?? "").localeCompare(String(b[custIdx] ?? ""));
    }
    return 0;
  });
}

/** A Home card heading: wraps to a second line beside its quick actions and "5 of 43, see all"
 *  link rather than being cut to "Late purchase …" (12-06); the whole title is on hover. */
export const HEAD_TITLE_CLASS = "line-clamp-2 min-w-0 break-words";

/** A list that shows fewer rows than there are says so: "8 of 9", never a bare "All" or a silent cut.
 *  null when everything is shown. */
export function shownOfTotal(shown: number, total: number): string | null {
  return shown > 0 && total > shown ? `${shown} of ${total}` : null;
}

/** The words the server puts before a late PO's data issues in its reason (``page_sql._late_value``):
 *  a header total that differs from its lines, unpriced lines, a header date that differs from a line's. */
export const DATA_CHECK = "data check:";

export interface LatePoBadgeState {
  tone: "stale" | "bad" | "warn";
  label: string;
  title?: string;
}

/** A Home Late purchase orders row badge. Days late are the server's, from a real expected date
 *  (an unreceived line's own, else the header's); no age makes a row "check dates". A row is
 *  flagged only for what the data says: probably closed (``stale``), or a data issue its reason
 *  names (header and lines disagree), shown beside the days, never instead of them. */
export function latePoBadgeState(p: {
  stale?: boolean | null;
  days_late?: number | null;
  reason?: string | null;
}): LatePoBadgeState | null {
  if (typeof p.days_late !== "number" || !Number.isFinite(p.days_late) || p.days_late <= 0) return null;
  if (p.stale) {
    return {
      tone: "stale",
      label: `${p.days_late} days · may be closed`,
      title: "Flagged for review: very old due date with no recent open activity; likely already closed or needs date cleanup.",
    };
  }
  const reason = p.reason ?? "";
  const at = reason.indexOf(DATA_CHECK);
  return {
    tone: p.days_late > 14 ? "bad" : "warn",
    label: at >= 0 ? `${p.days_late} days · check data` : `${p.days_late} days`,
    ...(reason ? { title: at >= 0 ? reason.slice(at) : reason } : {}),
  };
}

/** One total per currency for each money column of a list whose rows are in more than one
 *  currency (12-05 walk: CA$ and US$ rows with no total). Sums are taken in whole cents; a list in
 *  one currency, or with no currency column, has none (its rows already say one currency). */
export function totalsPerCurrency(rows: readonly (readonly unknown[])[], moneyCols: readonly { c: string; j: number }[], curCol: number): { currency: string; rows: number; sums: Record<string, number | null> }[] {
  if (curCol < 0) return [];
  const money = moneyCols.filter(({ c }) => MONEY_COL.test(c));
  if (money.length === 0) return [];
  const cents = new Map<string, Record<string, number>>();
  const counted = new Map<string, number>();
  for (const row of rows) {
    const cur = String(row[curCol] ?? "").trim().toUpperCase();
    if (!cur) continue;
    counted.set(cur, (counted.get(cur) ?? 0) + 1);
    const acc = cents.get(cur) ?? {};
    for (const { c, j } of money) {
      const n = numOf(row[j]);
      if (n == null) continue;
      acc[c] = (acc[c] ?? 0) + Math.round(n * 100);
    }
    cents.set(cur, acc);
  }
  if (cents.size < 2) return [];
  return [...cents.entries()].sort(([a], [b]) => (a === "CAD" ? -1 : b === "CAD" ? 1 : a.localeCompare(b))).map(([currency, acc]) => ({
    currency,
    rows: counted.get(currency) ?? 0,
    sums: Object.fromEntries(money.map(({ c }) => [c, acc[c] == null ? null : acc[c] / 100])),
  }));
}
export const MONEY_COL = /^(overdue|owed|amount|total|value|revenue|balance)/;

const numOf = (v: unknown) => (typeof v === "number" && Number.isFinite(v) ? v : typeof v === "string" && /^-?\d+(\.\d+)?$/.test(v.trim()) ? Number(v) : null);

/** The ids a Home card may read: the person's own tiles (the Insights list) and the model panels
 *  (operator_api/panel_answers.py). `@late` is the late purchase orders panel's own card. */
export function servedIds(catalog: readonly { id: string }[], panels: readonly { panel: string }[]): Set<string> {
  return new Set<string>(["@late", ...catalog.map((c) => c.id), ...panels.map((p) => p.panel)]);
}

/** A saved layout's cards that read an id the server still serves. A card naming an id that is
 *  gone (a removed measure, a retired fixed list) is left off and never read (12-09: a saved Home
 *  fired GET /api/insights/measure_stock_on_hand -> 404 on every visit). While the list of served
 *  ids is not read yet the cards that read ids wait (nothing is requested for them); when it could
 *  not be read they are kept (the card says its own error). */
export function servedMods(mods: readonly Mod[], served: Set<string> | null, listFailed: boolean): Mod[] {
  if (listFailed) return [...mods];
  const out: Mod[] = [];
  for (const m of mods) {
    if (m.type === "kpi" || m.type === "insight") {
      if (served && m.insight && served.has(m.insight)) out.push(m);
      else if (!m.insight && served) out.push(m);   // an empty slot offers its picker
      continue;
    }
    if (m.type === "pulse") {
      if (!served) continue;
      const kept = (m.metrics ?? []).filter((id) => served.has(id));
      if (kept.length > 0) out.push({ ...m, metrics: kept });
      continue;
    }
    out.push(m);
  }
  return out;
}

export function rateSourceCaption(source: string): string {
  switch (source) {
    case "sage_invoice_exchange_rate":
      return "Sage invoice rate";
    case "erp_invoice_exchange_rate":
      return "ERP invoice rate";
    case "invoice_exchange_rate":
      return "Invoice rate";
    case "missing":
      return "FX rate unavailable";
    default:
      return "No USD conversion";
  }
}

export const shortInsightTitle = (t: string): string =>
  t.replace(/^Measures?:\s*/i, "").replace(/,? last \d+ days?$/i, "");

const PCT_METRIC_RE = /(?:^|[\s_-])(?:rate|pct|percent|margin|ratio|share|yield)(?:$|[\s_-])|%/i;
const CURRENCY_CODE_RE = /^[A-Z]{3}$/;

export function isHomePercentMetric(item: InsightInfo, currency?: string | null): boolean {
  if (currency) return false;
  const unit = (item.measure as { unit?: string } | null | undefined)?.unit ?? "";
  if (/%|percent|pct|rate/i.test(unit)) return true;
  if (PCT_METRIC_RE.test(item.title ?? "") || PCT_METRIC_RE.test(item.id ?? "")) return true;
  return false;
}

export type HomeKpiFallback = {
  rawValue: number;
  currency: string | null;
  label: string;
  deltaPct: number | null;
  sparkline: number[];
  sparkLabels: string[];
};

function isTimeLikeChart(drawn: NonNullable<InsightResult["drawn"]>): boolean {
  const x = (drawn.x ?? "").trim();
  if (/(^|_)(date|day|week|month|quarter|year|period)s?$/i.test(x)) return true;
  return (
    drawn.labels.length >= 2 &&
    drawn.labels.every((l) => /^\d{4}-\d{2}|^(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\b/i.test(l.trim()))
  );
}

/** Lightweight scalar KPI fallback for Home cards without importing the full bento-layout engine. */
export function extractHomeKpiFallback(item: InsightInfo, result?: InsightResult | null): HomeKpiFallback | null {
  if (!result || result.not_measurable) return null;
  const drawn = result.drawn;

  if (drawn && drawn.kind === "kpi" && !drawn.panels?.length) {
    const firstSeries = drawn.series[0];
    if (!firstSeries) return null;
    const valid = firstSeries.values.filter((v): v is number => typeof v === "number" && Number.isFinite(v));
    if (valid.length === 0) return null;
    const latest = valid[valid.length - 1];
    const prev = valid.length >= 2 ? valid[valid.length - 2] : null;
    const isTime = isTimeLikeChart(drawn);
    const deltaPct = isTime && prev !== null && prev !== 0 ? ((latest - prev) / Math.abs(prev)) * 100 : null;
    const currency = drawn.currency && CURRENCY_CODE_RE.test(drawn.currency) ? drawn.currency : null;
    return {
      rawValue: latest,
      currency,
      label: drawn.labels[drawn.labels.length - 1] || firstSeries.name || item.title,
      deltaPct,
      sparkline: valid.slice(-12),
      sparkLabels: drawn.labels.slice(-12),
    };
  }

  if (!drawn && result.rows.length === 1 && result.columns.length > 0 && result.columns.length <= 4) {
    const row = result.rows[0];
    for (let i = result.columns.length - 1; i >= 0; i--) {
      const col = result.columns[i];
      if (/(^|_)(id|currency|currency_code|ccy)$/i.test(col)) continue;
      const n = parseListNum(row[i]);
      if (n !== null) {
        const ccyIdx = result.columns.indexOf(`${col}_currency`);
        const rawCcy = ccyIdx >= 0 ? String(row[ccyIdx] ?? "") : "";
        const ccy = CURRENCY_CODE_RE.test(rawCcy) ? rawCcy : null;
        return { rawValue: n, currency: ccy, label: col, deltaPct: null, sparkline: [], sparkLabels: [] };
      }
    }
  }

  if (drawn && !drawn.panels?.length && drawn.series.length === 1 && drawn.labels.length >= 2) {
    const s = drawn.series[0];
    const pairs: { label: string; value: number }[] = [];
    for (let i = 0; i < drawn.labels.length; i++) {
      const v = s.values[i];
      if (typeof v === "number" && Number.isFinite(v)) pairs.push({ label: drawn.labels[i], value: v });
    }
    if (pairs.length < 2) return null;
    const currency = drawn.currency && CURRENCY_CODE_RE.test(drawn.currency) ? drawn.currency : null;
    if (!isTimeLikeChart(drawn)) {
      const top = pairs.reduce((best, cur) => (cur.value > best.value ? cur : best), pairs[0]);
      const head = pairs.slice(0, 12);
      return {
        rawValue: top.value,
        currency,
        label: top.label,
        deltaPct: null,
        sparkline: head.map((p) => p.value),
        sparkLabels: head.map((p) => p.label),
      };
    }
    const latest = pairs[pairs.length - 1];
    const prev = pairs[pairs.length - 2];
    const tail = pairs.slice(-12);
    return {
      rawValue: latest.value,
      currency,
      label: latest.label,
      deltaPct: prev.value !== 0 ? ((latest.value - prev.value) / Math.abs(prev.value)) * 100 : null,
      sparkline: tail.map((p) => p.value),
      sparkLabels: tail.map((p) => p.label),
    };
  }
  return null;
}

const PREFERRED_PULSE_IDS = [
  "measure_revenue",
  "measure_gross_margin",
  "measure_orders_booked",
  "measure_receivables_overdue_net",
  "measure_open_orders",
  "measure_late_orders",
  "measure_purchase_orders_placed",
  "measure_batches_on_hold",
];

export function pickDefaultPulseIds(items: readonly InsightInfo[], max = 4): string[] {
  if (items.length <= max) return items.map((it) => it.id);
  const picked: string[] = [];
  const seen = new Set<string>();
  const add = (id: string) => {
    if (seen.has(id) || picked.length >= max) return;
    seen.add(id);
    picked.push(id);
  };
  for (const it of items) if (it.saved) add(it.id);
  const byId = new Set(items.map((it) => it.id));
  for (const id of PREFERRED_PULSE_IDS) if (byId.has(id)) add(id);
  for (const it of items) if (it.measure) add(it.id);
  for (const it of items) add(it.id);
  return picked;
}

export type HomeChartKind = "table" | "bar" | "horizontal_bar" | "line" | "area" | "pie" | "kpi";
export const HOME_CHART_KIND_SET = new Set<string>(["table", "bar", "horizontal_bar", "line", "area", "pie", "kpi"]);

export function readHomeChartKind(m: Mod): HomeChartKind | undefined {
  const raw = m.view?.chartKind;
  return typeof raw === "string" && HOME_CHART_KIND_SET.has(raw) ? (raw as HomeChartKind) : undefined;
}

const dshort = (s: string) => s.replace(/,?\s*\d{4}$/, "");

function formatCurrencyMentions(text: string): string {
  const fmt = (whole: string, frac: string | undefined, cur: string) => {
    const num = Number(`${whole.replace(/,/g, "")}${frac ? `.${frac}` : ""}`);
    if (!Number.isFinite(num)) return null;
    const sym = cur === "EUR" ? "€" : cur === "GBP" ? "£" : "$";
    const formatted = new Intl.NumberFormat("en-US", {
      minimumFractionDigits: frac ? 2 : 0,
      maximumFractionDigits: frac ? 2 : 0,
    }).format(num);
    return `${sym}${formatted} ${cur}`;
  };
  return text
    .replace(
      /(^|[^\w$.,])(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{1,2}))?\s+(USD|CAD|EUR|GBP)\b/g,
      (_m, prefix: string, whole: string, frac: string | undefined, cur: string) => {
        const f = fmt(whole, frac, cur);
        return f ? `${prefix}${f}` : _m;
      },
    )
    .replace(
      /(^|[^\w$.,])(USD|CAD|EUR|GBP)\s+(\d{1,3}(?:,\d{3})*|\d+)(?:\.(\d{1,2}))?\b/g,
      (_m, prefix: string, cur: string, whole: string, frac: string | undefined) => {
        const f = fmt(whole, frac, cur);
        return f ? `${prefix}${f}` : _m;
      },
    );
}

function escapeRe(s: string): string {
  return s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function cleanNeedCopy(raw: string, title?: string | null): string {
  let out = decodeEscapes(raw)
    .replace(/\s*Only you can see this\.?\s*$/i, "")
    .replace(/\s*\(not rechecked since the rules changed[^)]*\)/gi, "")
    .replace(
      /This could not be re-checked\s*\(the reading of its message is gone\)\.?/gi,
      "Original message is no longer available for re-checking.",
    )
    .replace(
      /the reading of its message is gone/gi,
      "the original message is no longer available",
    )
    .trim();
  if (title && title.trim()) {
    const dupRe = new RegExp(`\\s*\\(${escapeRe(title.trim())}\\)\\s*$`, "i");
    out = out.replace(dupRe, "").trim();
  }
  return formatCurrencyMentions(out);
}

export const lineOfNeed = (i: HomeNeedItem): string =>
  cleanNeedCopy(i.line === "Only you can see this." ? i.quote ?? "" : i.line, i.title);

export function presentNeedItem(i: HomeNeedItem): { title: string; sub: string } {
  let sub = stripPreparedLead(lineOfNeed(i));
  const rawTitle = stripPreparedLead(i.title);
  if (i.object_type === "Batch" && rawTitle) {
    const hold = /quality hold since it was made on ([A-Z][a-z]{2} \d{1,2}, \d{4})/.exec(sub);
    const product = /\((.+)\) is on quality hold/.exec(sub)?.[1];
    return { title: `Batch ${rawTitle}`, sub: [product, hold ? `on hold since ${dshort(hold[1])}` : null].filter(Boolean).join(", ") || sub };
  }
  if (rawTitle && sub.toLowerCase().startsWith(rawTitle.toLowerCase())) {
    sub = sub.slice(rawTitle.length).replace(/^[\s,:.-]+/, "");
  }
  let cleanTitle = stripPreparedLead(cleanLeadingHandle(rawTitle));
  let cleanSub = stripPreparedLead(cleanNeedCopy(cleanLeadingHandle(sub, i.kind !== "alert" ? i.person : null), cleanTitle));
  if (!cleanTitle) {
    const askLine = stripPreparedLead(cleanNeedCopy(i.ask ?? ""));
    const quoteLine = (cleanNeedCopy(i.quote ?? "") || "")
      .split("\n")
      .map((l) => stripPreparedLead(l))
      .find((l) => l && !/^(hi|hello|hey|thanks|thank you)\b/i.test(l)) ?? "";
    const firstFact = stripPreparedLead(cleanNeedCopy(i.facts?.[0] ?? ""));
    const synthesized =
      askLine ||
      cleanSub ||
      quoteLine ||
      firstFact ||
      (i.object_type && i.object_id ? `${typeLabel(i.object_type)} ${i.object_id}` : "") ||
      (i.person ? `Message from ${formatPersonName(i.person)}` : "Action item");
    cleanTitle = synthesized.length > 90 ? `${synthesized.slice(0, 88).trimEnd()}…` : synthesized;
    if (cleanSub && cleanSub.toLowerCase() === synthesized.toLowerCase()) {
      cleanSub = quoteLine && quoteLine.toLowerCase() !== synthesized.toLowerCase() ? quoteLine : "";
    }
  }
  if (/^\d{5,}$/.test(cleanTitle)) {
    const orderForMatch = /^Order\s+([A-Z0-9-]+)\s+for\s+(.+?)\s+(lost\b.+|billed\b.+|cost\b.+|is\b.+|has\b.+)$/i.exec(cleanSub);
    if (orderForMatch) {
      const [, orderNo, customer, rest] = orderForMatch;
      const invoiceId = cleanTitle;
      cleanTitle = `${customer.trim()} · Order ${orderNo}`;
      cleanSub = `Invoice ${invoiceId} ${rest.charAt(0).toLowerCase()}${rest.slice(1)}`;
    } else if (i.object_type) {
      cleanTitle = `${typeLabel(i.object_type)} ${cleanTitle}`;
    }
  }
  return { title: cleanTitle, sub: cleanSub };
}

const HOME_COL_ACRONYM = new Set(["po", "pos", "so", "id", "qc", "sku", "uom", "cad", "usd", "eur", "eta", "bc", "mo", "gl", "ap", "ar", "url", "sql", "fm", "coa", "lc", "qa"]);
const HOME_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const HOME_ISO = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?)?$/;

/** Lightweight column label formatter for Home insight tables (avoids bundling full 600-line answer-format.tsx). */
export function homeColLabel(h: string): string {
  const s = (h ?? "").trim();
  if (!s || !/^[A-Za-z0-9_]+$/.test(s)) return s;
  if (/^(?:n|cnt|count)$/i.test(s)) return "Count";
  const raw = s.includes("_") || s === s.toLowerCase() || s === s.toUpperCase();
  if (!raw) return s;
  const words = s.toLowerCase().split(/_+/).filter(Boolean);
  const label = words
    .map((w, i) => (HOME_COL_ACRONYM.has(w) ? (w === "pos" ? "POs" : w.toUpperCase()) : i === 0 ? w[0].toUpperCase() + w.slice(1) : w))
    .join(" ");
  return label.replace(/^Vendor (name|number|code)$/i, "Supplier $1");
}

/** Lightweight cell date formatter for Home insight tables. */
export function homeCellText(v: string | null | undefined): string {
  const s = (v ?? "").trim();
  const m = HOME_ISO.exec(s);
  if (!m) return s;
  const [, y, mo, d, hh, mm, zone] = m;
  const month = HOME_MONTHS[Number(mo) - 1];
  if (!month) return s;
  if (!hh) return `${Number(d)} ${month} ${y}`;
  if (zone) {
    const t = new Date(s);
    if (!Number.isNaN(t.getTime())) {
      return t
        .toLocaleString("en-US", {
          day: "numeric",
          month: "short",
          year: "numeric",
          hour: "numeric",
          minute: "2-digit",
          timeZone: "America/Toronto",
        })
        .replace(/^(\w+) (\d+), (\d+),/, "$2 $1 $3,");
    }
  }
  return `${Number(d)} ${month} ${y}, ${hh}:${mm}`;
}
