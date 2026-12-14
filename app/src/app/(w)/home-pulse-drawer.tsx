"use client";

import { Check, Plus, RotateCcw, Search, X } from "@/lib/icons";
import { useMemo, useState } from "react";
import { Dialog } from "radix-ui";
import type { InsightInfo } from "@/lib/types";
import { useGlass } from "./glass";
import { shortInsightTitle as short } from "./home-modules";

const PULSE_DOMAIN_ORDER = ["Finance", "Sales", "Purchasing", "Operations", "Quality", "Customers", "Team"];

function pulseDomainOf(item: InsightInfo): string {
  const base = ((item as InsightInfo & { group?: string }).group || "").replace(/^Measures:\s*/i, "").trim();
  if (!base) return "Other";
  if (/^(?:qa\/qc|qa|qc|quality)$/i.test(base)) return "Quality";
  if (/^(?:customer\s+service|customers|service)$/i.test(base)) return "Customers";
  if (/^(?:operations|production|manufacturing|warehouse|plant)$/i.test(base)) return "Operations";
  if (/^(?:team|org|waiting|decisions|people|leadership|company)$/i.test(base)) return "Team";
  return base;
}

export function PulseMetricsDrawer({
  open,
  onClose,
  allItems,
  selectedIds,
  onToggle,
  onReset,
}: {
  open: boolean;
  onClose: () => void;
  allItems: InsightInfo[];
  selectedIds: Set<string>;
  onToggle: (item: InsightInfo) => void;
  onReset: () => void;
}) {
  const glass = useGlass<HTMLDivElement>({ bezel: 18, depth: 26, blur: 14 });
  const [query, setQuery] = useState("");
  const [domain, setDomain] = useState("All");
  const domains = useMemo(() => {
    const counts = new Map<string, number>();
    for (const it of allItems) {
      const d = pulseDomainOf(it);
      counts.set(d, (counts.get(d) ?? 0) + 1);
    }
    const sorted = [...counts.keys()].sort((a, b) => {
      const ia = PULSE_DOMAIN_ORDER.indexOf(a);
      const ib = PULSE_DOMAIN_ORDER.indexOf(b);
      if (ia >= 0 && ib >= 0) return ia - ib;
      if (ia >= 0) return -1;
      if (ib >= 0) return 1;
      return a.localeCompare(b);
    });
    return [{ name: "All", count: allItems.length }, ...sorted.map((name) => ({ name, count: counts.get(name) ?? 0 }))];
  }, [allItems]);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return allItems.filter((it) => {
      if (domain !== "All" && pulseDomainOf(it) !== domain) return false;
      if (!q) return true;
      return `${it.title} ${it.about ?? ""} ${(it as InsightInfo & { group?: string }).group ?? ""}`.toLowerCase().includes(q);
    });
  }, [allItems, domain, query]);
  return (
    <Dialog.Root open={open} onOpenChange={(o) => !o && onClose()}>
      <Dialog.Portal>
        <Dialog.Overlay className="w-scrim fixed inset-0 z-50 bg-[var(--w-scrim)] backdrop-blur-[2px]" />
        <Dialog.Content
          ref={glass}
          data-dir="w"
          data-testid="pulse-metrics-drawer"
          onOpenAutoFocus={(e) => e.preventDefault()}
          className="wn glass sheet fixed inset-y-3 right-3 z-50 flex w-[480px] max-w-[calc(100%-24px)] flex-col overflow-clip rounded-[var(--r-sheet)]"
        >
          <div className="flex items-start justify-between gap-3 border-b border-[var(--w-line)] px-5 py-4">
            <div className="min-w-0">
              <Dialog.Title className="t-page">Pulse metrics</Dialog.Title>
              <Dialog.Description className="mt-0.5 text-[12.5px] text-[var(--w-ink-3)] tabular-nums">
                {selectedIds.size} shown on Home · {allItems.length} available
              </Dialog.Description>
            </div>
            <Dialog.Close aria-label="Close Pulse metrics" className="btn btn-quiet btn-sm !px-2"><X className="size-5" /></Dialog.Close>
          </div>
          <div className="space-y-2.5 border-b border-[var(--w-line)] px-5 py-3">
            <label className="flex h-9 items-center gap-2 rounded-[10px] border border-[var(--w-line)] bg-[var(--w-canvas)] px-3 text-[13.5px]">
              <Search className="size-3.5 shrink-0 text-[var(--w-ink-3)]" aria-hidden />
              <input
                type="search"
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search measures and metrics"
                aria-label="Search Pulse metrics"
                className="min-w-0 flex-1 bg-transparent outline-none placeholder:text-[var(--w-ink-3)]"
              />
            </label>
            <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label="Filter metrics by area">
              {domains.map((d) => (
                <button
                  key={d.name}
                  type="button"
                  aria-pressed={domain === d.name}
                  onClick={() => setDomain(d.name)}
                  className={`inline-flex h-6 shrink-0 cursor-pointer items-center gap-1 rounded-md px-2 text-[11.5px] font-medium whitespace-nowrap transition-colors ${
                    domain === d.name
                      ? "bg-[var(--w-accent)] text-[var(--w-on-accent)]"
                      : "bg-[var(--w-well)] text-[var(--w-ink-2)] hover:text-[var(--w-ink)]"
                  }`}
                >
                  <span>{d.name}</span>
                  <span className="num opacity-75">{d.count}</span>
                </button>
              ))}
            </div>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto overscroll-contain px-5 py-3">
            <ul className="card overflow-hidden">
              {filtered.slice(0, 60).map((it, idx) => {
                const active = selectedIds.has(it.id);
                return (
                  <li key={it.id} className={`flex items-center gap-3 px-4 py-2.5 ${idx ? "border-t border-[var(--w-line)]" : ""}`}>
                    <span className="min-w-0 flex-1">
                      <span className="line-clamp-2 block text-[14px] leading-5 font-medium">{short(it.title)}</span>
                      <span className="block text-[12px] text-[var(--w-ink-3)]">{pulseDomainOf(it)}</span>
                    </span>
                    <button
                      type="button"
                      onClick={() => onToggle(it)}
                      className={`btn btn-sm shrink-0 ${active ? "btn-soft" : ""}`}
                    >
                      {active ? <Check className="size-3.5" aria-hidden /> : <Plus className="size-3.5" aria-hidden />}
                      <span>{active ? "Shown" : "Add"}</span>
                    </button>
                  </li>
                );
              })}
              {filtered.length === 0 && (
                <li className="px-4 py-4 text-[14px] text-[var(--w-ink-2)]">No metrics match that filter.</li>
              )}
            </ul>
          </div>
          <div className="flex items-center justify-between gap-3 border-t border-[var(--w-line)] bg-[var(--w-canvas)] px-5 py-3">
            <button type="button" onClick={onReset} className="btn btn-quiet btn-sm">
              <RotateCcw className="size-3.5" aria-hidden />
              <span>Reset Pulse defaults</span>
            </button>
            <button type="button" onClick={onClose} className="btn btn-primary btn-sm">Done</button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  );
}
