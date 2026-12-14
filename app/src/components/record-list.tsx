"use client";

import { ArrowDown, ArrowUp, Building2, Calendar, Check, ChevronDown, CircleDollarSign, CircleDot, Columns3, FileText, Hash, MessageSquareText, Search, Type, UserRound, Workflow, X } from "@/lib/icons";
import Link from "next/link";
import { DropdownMenu } from "radix-ui";
import { ExcelExportButton } from "@/components/excel-export-button";
import { useRouter } from "next/navigation";
import { useEffect, useMemo, useRef, useState } from "react";
import { LoadProblem } from "@/components/ui/notice";
import { Pending } from "@/components/ui/skeleton";
import { StoredAge } from "@/components/ui/stored-age";
import { getRecordList, isSsrHydratingInBrowser, prefetchRecordHref, prefetchRecordList, recordListPath, requestAssistJob, ASSIST_JOB_CONFIRM } from "@/lib/api";
import { askPortHref, portToAsk } from "@/lib/ask-port";
import { cn } from "@/lib/cn";
import { plainError } from "@/lib/errors";
import { safeHref } from "@/lib/format";
import { hoverPrefetchProps } from "@/lib/prefetch";
import { useRead } from "@/lib/use-read";
import type { BizCell, RecordList as List } from "@/lib/types";
import { Cell } from "./biz-cell";

const PAGE = 25;
const group = (n: number) => n.toLocaleString("en-CA");

/** A column holding amounts, dates or counts reads best newest or largest first. */
function startsDescending(rows: BizCell[][], i: number): boolean {
  return rows.some((r) => r[i]?.money || r[i]?.day || r[i]?.number);
}

/** The cell of a row that says nothing (no value on record) reads blank, never dot spam. */
function isEmpty(c: BizCell | undefined): boolean {
  if (!c) return true;
  if (c.hidden || c.number != null || c.day || c.money) return false;
  const t = c.text?.trim() ?? "";
  return t === "" || t === "·" || t === "-" || t === "\u2013" || t === "\u2014";
}

function displayColumnLabel(label: string): string {
  return label.replace(/^Vendor (name|number|code)$/i, "Supplier $1");
}

const NON_LATE_VERDICTS = new Set([
  "nothing_outstanding",
  "nothing outstanding",
  "stale",
  "probably_closed",
  "probably closed",
  "late (not counted)",
  "neither",
  "closed",
  "cancelled",
  "canceled",
  "received",
  "completed",
  "on_time",
  "on time",
]);

/**
 * Plain-English verdict display with calm monochrome/restrained typography (ZERO noisy colored boxes).
 * Explicitly ensures `nothing_outstanding`, `stale`, and `late (not counted)` are NEVER presented as late.
 */
export function formatVerdict(raw: string): { label: string; title?: string; tone?: string; dot?: string } | null {
  const key = raw.trim().toLowerCase();
  if (!key || key === "neither" || key === "none" || key === "n/a") {
    return { label: "-", tone: "text-faint" };
  }
  if (key === "nothing_outstanding" || key === "nothing outstanding") {
    return {
      label: "Closed",
      title: "Nothing outstanding on this order",
      tone: "text-muted",
    };
  }
  if (key === "stale" || key === "probably_closed" || key === "probably closed") {
    return {
      label: "Stale",
      title: "No recent activity; excluded from active late orders",
      tone: "text-faint",
    };
  }
  if (key === "late (not counted)") {
    return {
      label: "Late (excluded)",
      title: "Excluded from the active late count (e.g. non-counted or pilot record)",
      tone: "text-faint",
    };
  }
  if (key === "late") {
    return { label: "Late", tone: "font-medium text-late", dot: "bg-dot-late" };
  }
  if (key === "on_time" || key === "on time") {
    return { label: "On time", tone: "text-muted", dot: "bg-dot-ok" };
  }
  if (key === "at_risk" || key === "at risk") {
    return { label: "At risk", tone: "font-medium text-risk", dot: "bg-dot-risk" };
  }
  if (key === "unknown") {
    return { label: "Unknown", tone: "text-faint" };
  }
  return null;
}

/** Calm monochrome formatting for status columns (open, closed, cancelled, etc.) with zero colored boxes. */
function statusTone(raw: string): string {
  const key = raw.trim().toLowerCase();
  if (key === "open" || key === "released" || key === "active") return "text-fg font-medium";
  if (key === "closed" || key === "completed" || key === "received" || key === "invoiced" || key === "paid") {
    return "text-muted";
  }
  if (key === "cancelled" || key === "canceled" || key === "void" || key === "draft" || key === "stale") {
    return "text-faint";
  }
  return "text-muted";
}

/** Capitalize raw lowercase status values (e.g. "open" -> "Open", "closed" -> "Closed", "cancelled" -> "Cancelled"). */
export function formatStatusLabel(raw: string): string {
  const trimmed = raw.trim();
  if (!trimmed) return "";
  const normalized = trimmed.replace(/_/g, " ");
  if (normalized !== normalized.toLowerCase()) return normalized;
  return normalized.charAt(0).toUpperCase() + normalized.slice(1);
}

/** True only when a row is genuinely actively late (never true for nothing_outstanding, stale, or excluded rows). */
export function isRowActivelyLate(row: BizCell[], columnKeys: string[]): boolean {
  const vIdx = columnKeys.indexOf("verdict");
  const sIdx = columnKeys.indexOf("status");
  const statusVal = (sIdx >= 0 ? row[sIdx]?.text ?? "" : "").trim().toLowerCase();
  if (["closed", "cancelled", "canceled", "completed", "received", "void"].includes(statusVal)) {
    return false;
  }
  if (vIdx >= 0) {
    const v = (row[vIdx]?.text ?? "").trim().toLowerCase();
    if (!v || NON_LATE_VERDICTS.has(v)) return false;
    return v === "late";
  }
  return false;
}

const UNIT_RATE_COL = /(?:^|_)(?:unit_price|unit_cost|price_per|cost_per|rate)(?:$|_)/i;
const LOW_PRIORITY_META_COL = /^(?:as_of|source_of_record|is_source_of_record|source_system|updated_at|synced_at|created_at|captured_at)$/i;
const WIDE_NAME_COL = /^(?:name|customer|supplier|vendor|product|description|title|account|company)$/i;
const CLOSED_STATUS_KEYS = new Set(["closed", "completed", "received", "invoiced", "paid", "shipped", "posted"]);
const DEFAULT_MAX_COLS = 7;

type QuickFilterMode = "all" | "open" | "late";
type ListReadOptions = { filters?: Record<string, string>; q?: string; sort?: string; direction?: string; offset?: number; facets?: boolean };

type SavedListState = {
  filters?: Record<string, string>;
  text?: string;
  sort?: { key: string; direction: "asc" | "desc" } | null;
  page?: number;
};

function listStateKey(view: string): string {
  const path = typeof window !== "undefined" ? window.location.pathname : "";
  return `plx.rl:${path}:${view}`;
}

function consumeListState(view: string): SavedListState | null {
  try {
    if (typeof window === "undefined") return null;
    const key = listStateKey(view);
    const raw = window.sessionStorage.getItem(key);
    if (!raw) return null;
    window.sessionStorage.removeItem(key);
    const parsed = JSON.parse(raw) as SavedListState;
    return parsed && typeof parsed === "object" ? parsed : null;
  } catch {
    return null;
  }
}

export function RecordList({
  view,
  initialSort,
  externalQuery,
  onClearExternalQuery,
  onMatchCountChange,
  searchHint,
  segments,
  hideFilters,
}: {
  view: string;
  /** The list's own quick segments (each a set of filters), in place of All / Open / Late. */
  segments?: { id: string; label: string; filters: Record<string, string> }[];
  /** Filter keys the segments already cover, so their dropdowns are not shown twice. */
  hideFilters?: string[];
  initialSort?: { key: string; direction: "asc" | "desc" };
  externalQuery?: string;
  onClearExternalQuery?: () => void;
  /** Reports loaded row count for the current query (or null while reading/debouncing). */
  onMatchCountChange?: (count: number | null) => void;
  /** The placeholder of the list's own search, where it stands in for a page's search row. */
  searchHint?: string;
}) {
  const router = useRouter();
  const restored = useRef<SavedListState | null | undefined>(undefined);
  if (restored.current === undefined) {
    restored.current = isSsrHydratingInBrowser() ? null : consumeListState(view);
  }
  const [filters, setFilters] = useState<Record<string, string>>(() => restored.current?.filters ?? {});
  const [text, setText] = useState(() => restored.current?.text ?? "");
  const controlledSearch = externalQuery !== undefined;
  const activeText = controlledSearch ? externalQuery : text;
  const [q, setQ] = useState(() => (controlledSearch ? externalQuery.trim() : (restored.current?.text ?? "").trim()));
  const [sort, setSort] = useState<{ key: string; direction: "asc" | "desc" } | null>(() =>
    restored.current && "sort" in restored.current ? (restored.current.sort ?? null) : (initialSort ?? null),
  );
  const [page, setPage] = useState(() => restored.current?.page ?? 0);
  const [offered, setOffered] = useState<List["filters"]>([]);
  const [clientQuickMode, setClientQuickMode] = useState<QuickFilterMode>("all");

  useEffect(() => {
    if (restored.current !== null) return;
    const savedState = consumeListState(view);
    if (!savedState) return;
    restored.current = savedState;
    if (savedState.filters) setFilters(savedState.filters);
    if (!controlledSearch && typeof savedState.text === "string") {
      setText(savedState.text);
      setQ(savedState.text.trim());
    }
    if ("sort" in savedState) setSort(savedState.sort ?? null);
    if (typeof savedState.page === "number") setPage(savedState.page);
  }, [controlledSearch, view]);

  const persistBeforeLeave = () => {
    try {
      if (typeof window === "undefined") return;
      const hasCustomSort = (sort?.key ?? null) !== (initialSort?.key ?? null) || (sort?.direction ?? null) !== (initialSort?.direction ?? null);
      const hasFilters = Object.values(filters).some(Boolean);
      const hasText = !controlledSearch && text.trim() !== "";
      if (page === 0 && !hasFilters && !hasText && !hasCustomSort) return;
      const payload: SavedListState = { filters, text: controlledSearch ? "" : text, sort, page };
      window.sessionStorage.setItem(listStateKey(view), JSON.stringify(payload));
    } catch {
      // sessionStorage unavailable
    }
  };

  useEffect(() => {
    const t = window.setTimeout(() => {
      const next = activeText.trim();
      setQ((was) => {
        if (was !== next) setPage(0);
        return next;
      });
    }, 250);
    return () => window.clearTimeout(t);
  }, [activeText]);

  const narrow = Object.values(filters).some(Boolean) || q !== "";
  const initialRead = page === 0 && !narrow && (sort?.key ?? null) === (initialSort?.key ?? null) && (sort?.direction ?? null) === (initialSort?.direction ?? null);
  const options: ListReadOptions = { filters, q, sort: sort?.key, direction: sort?.direction, offset: page * PAGE, facets: initialRead };
  const path = recordListPath(view, options);
  const { data: got, error: problem, retry, at } = useRead<List>(path, (signal) => getRecordList(view, options, signal));

  useEffect(() => {
    if (got?.view === view && Array.isArray(got.filters) && got.filters.length) setOffered(got.filters);
  }, [got, view]);

  const shown = got && got.view === view ? got : null;
  const rawRows = useMemo(() => shown?.table?.rows ?? [], [shown]);
  const allChoices = offered.length ? offered : (shown?.filters ?? []);
  const choices = hideFilters?.length ? allChoices.filter((f) => !hideFilters.includes(f.key)) : allChoices;
  const segKeys = useMemo(() => [...new Set((segments ?? []).flatMap((g) => Object.keys(g.filters)))], [segments]);
  const activeSegment = segments
    ? (segments.find((g) => { const ks = Object.keys(g.filters); return segKeys.every((k) => (filters[k] ?? "") === (g.filters[k] ?? "")) && (ks.length > 0 || segKeys.every((k) => !filters[k])); })?.id ?? null)
    : null;
  const applySegment = (g: { filters: Record<string, string> }) => {
    setPage(0);
    setClientQuickMode("all");
    setFilters((cur) => { const next = { ...cur }; for (const k of segKeys) delete next[k]; return { ...next, ...g.filters }; });
  };

  // Quick filter capabilities: only show All | Open | Late on order views (never Suppliers, Customers, Products, or Invoices)
  const columnKeys = shown?.column_keys ?? [];
  const statusFacet = allChoices.find((f) => f.key === "status");
  const verdictFacet = allChoices.find((f) => f.key === "verdict");
  const openServerOption = (statusFacet?.options ?? []).find((o) => (o.value ?? "").trim().toLowerCase() === "open");
  // Strictly exact "late" (NEVER "late (not counted)", "nothing_outstanding", or "stale")
  const lateServerOption = (verdictFacet?.options ?? []).find((o) => (o.value ?? "").trim().toLowerCase() === "late");
  const nonOrderQuickView = /(?:supplier|customer|chain|product|item|invoice|credit_memo|shipment|receipt|quote|person|people|contact)/i.test(view);
  const hasQuickFilter = !nonOrderQuickView && Boolean(openServerOption || lateServerOption || columnKeys.includes("verdict") || columnKeys.includes("status"));

  const activeQuickMode: QuickFilterMode = useMemo(() => {
    if (lateServerOption && filters.verdict === lateServerOption.value) return "late";
    if (openServerOption && filters.status === openServerOption.value && !filters.verdict) return "open";
    return clientQuickMode;
  }, [lateServerOption, openServerOption, filters.verdict, filters.status, clientQuickMode]);

  const applyQuickFilter = (mode: QuickFilterMode) => {
    setPage(0);
    if (mode === "all") {
      setClientQuickMode("all");
      setFilters((cur) => {
        const next = { ...cur };
        delete next.status;
        delete next.verdict;
        return next;
      });
      return;
    }
    if (mode === "open") {
      if (openServerOption) {
        setClientQuickMode("all");
        setFilters((cur) => {
          const next: Record<string, string> = { ...cur, status: openServerOption.value };
          delete next.verdict;
          return next;
        });
      } else {
        setClientQuickMode("open");
      }
      return;
    }
    if (mode === "late") {
      if (lateServerOption) {
        setClientQuickMode("all");
        setFilters((cur) => {
          const next: Record<string, string> = { ...cur, verdict: lateServerOption.value };
          delete next.status;
          return next;
        });
      } else {
        setClientQuickMode("late");
      }
    }
  };

  // Client-side fallback filter when a view lacks server facets for Open / Late
  const rows = useMemo(() => {
    if (!shown) return rawRows;
    if (clientQuickMode === "all") return rawRows;
    const keys = shown.column_keys;
    if (clientQuickMode === "late") {
      return rawRows.filter((r) => isRowActivelyLate(r, keys));
    }
    // clientQuickMode === "open"
    const sIdx = keys.indexOf("status");
    const vIdx = keys.indexOf("verdict");
    return rawRows.filter((r) => {
      const s = (sIdx >= 0 ? r[sIdx]?.text ?? "" : "").trim().toLowerCase();
      const v = (vIdx >= 0 ? r[vIdx]?.text ?? "" : "").trim().toLowerCase();
      if (["closed", "cancelled", "canceled", "completed", "received", "void"].includes(s)) return false;
      if (v === "nothing_outstanding" || v === "nothing outstanding" || v === "stale" || v === "probably_closed") return false;
      return s === "" || s === "open" || s === "released" || s === "active";
    });
  }, [shown, rawRows, clientQuickMode]);

  // columns: an empty column, or one that repeats another (a lot number equal to its batch code),
  // starts hidden; anyone can show or hide any column, kept per list in this browser
  const colKey = `workbench.list.cols:${view}`;
  const [colPrefs, setColPrefs] = useState<Record<string, boolean>>({});
  useEffect(() => { try { setColPrefs(JSON.parse(localStorage.getItem(colKey) || "{}")); } catch { setColPrefs({}); } }, [colKey]);
  const autoHidden = useMemo(() => {
    const hide = new Set<number>();
    const text = (c: BizCell | undefined) => String(c?.text ?? c?.number ?? c?.money?.amount ?? "").trim();
    // Low-priority metadata columns (As of, Source of record, timestamps) start tucked in Columns
    // when a table is wide, preventing right-edge clipping at 1440px (e.g. Sales orders, Late POs).
    if (columnKeys.length > DEFAULT_MAX_COLS) {
      columnKeys.forEach((k, i) => {
        if (i === 0) return;
        if (LOW_PRIORITY_META_COL.test(k)) hide.add(i);
      });
    }
    // an empty/mostly-blank column needs >= 5 rows to tell; an exact duplicate (lot === batch)
    // is already clear across 2+ rows
    if (rows.length >= 2) {
      columnKeys.forEach((k, i) => {
        if (i === 0 || hide.has(i)) return;
        if (rows.length >= 5) {
          const blank = rows.filter((r) => isEmpty(r[i]) || text(r[i]) === "-" || text(r[i]) === "\u2014").length;
          if (blank === rows.length) { hide.add(i); return; }
          // a column nearly always blank (a code filled on one row in ten) starts hidden too; a name
          // column stays, its blanks simply left blank
          if (blank / rows.length >= 0.8 && !/(product|name|description|title|customer|supplier)/.test(k)) { hide.add(i); return; }
        }
        for (let j = 0; j < i; j++) if (rows.every((r) => text(r[i]) !== "" && text(r[i]) === text(r[j]))) { hide.add(i); return; }
      });
    }
    // Cap default visible columns to DEFAULT_MAX_COLS even when a quick filter narrows to 1-4 rows
    // (e.g. Purchase orders -> Late), hiding trailing overflow columns behind the Columns picker.
    const remaining = columnKeys.map((_, i) => i).filter((i) => !hide.has(i));
    if (remaining.length > DEFAULT_MAX_COLS) {
      for (let idx = remaining.length - 1; idx >= 0 && remaining.length - (hide.size > 0 ? 0 : 0) > DEFAULT_MAX_COLS; idx--) {
        const colIdx = remaining[idx];
        if (colIdx === 0) continue;
        hide.add(colIdx);
        remaining.splice(idx, 1);
      }
    }
    return hide;
  }, [rows, columnKeys]);
  const visible = (i: number) => colPrefs[columnKeys[i] ?? String(i)] ?? !autoHidden.has(i);
  const setCol = (i: number, on: boolean) => { const next = { ...colPrefs, [columnKeys[i] ?? String(i)]: on }; setColPrefs(next); try { localStorage.setItem(colKey, JSON.stringify(next)); } catch { /* this visit only */ } };
  // selection for bulk actions, by row
  const [picked, setPicked] = useState<Set<number>>(new Set());
  useEffect(() => { setPicked(new Set()); }, [view, shown?.offset]);
  const [handing, setHanding] = useState<"idle" | "busy" | "done" | "failed">("idle");
  useEffect(() => { setHanding("idle"); }, [picked]);

  const busy = !shown || at !== null;
  const querySettled = !busy && activeText.trim() === q;
  useEffect(() => {
    if (!onMatchCountChange) return;
    onMatchCountChange(querySettled ? rows.length : null);
  }, [onMatchCountChange, querySettled, rows.length]);
  if (problem) return <LoadProblem message={plainError(problem)} onRetry={retry} />;
  if (!shown) return <Pending label="Reading the list" />;

  const first = shown.offset + 1;
  const last = shown.offset + rows.length;
  const totalPages = Math.max(1, Math.ceil(shown.total / PAGE));
  const active = sort?.key ?? shown.sort;
  const direction = sort?.direction ?? shown.direction;
  const narrowed = q !== "" || Object.values(filters).some(Boolean) || clientQuickMode !== "all";
  const clearAll = () => {
    setPage(0);
    setText("");
    setFilters({});
    setClientQuickMode("all");
    onClearExternalQuery?.();
  };
  const choose = (i: number) => {
    const k = shown.column_keys[i];
    setPage(0);
    setSort(active === k ? { key: k, direction: direction === "asc" ? "desc" : "asc" } : { key: k, direction: startsDescending(rows, i) ? "desc" : "asc" });
  };

  const verdictColIdx = columnKeys.indexOf("verdict");
  const statusColIdx = columnKeys.indexOf("status");

  return (
    <section aria-label={shown.title} data-testid={`record-list-${view}`} aria-busy={busy} className="space-y-3">
      <StoredAge at={at} />

      {/* Compact Operational Filter Bar: every control aligned on one crisp horizontal baseline */}
      <div className="rl-bar flex flex-wrap items-center justify-between gap-3 text-[12.5px]">
        <div className="rl-filters flex flex-wrap items-center gap-x-3 gap-y-2">
          {segments && (
            <div role="group" aria-label="Quick filter" data-testid="record-quick-filter" className="inline-flex h-8 items-center rounded-md border border-border bg-bg p-0.5">
              {segments.map((g) => {
                const segFilters = (() => { const next = { ...filters }; for (const k of segKeys) delete next[k]; return { ...next, ...g.filters }; })();
                return (
                <button key={g.id} type="button" aria-pressed={activeSegment === g.id} onClick={() => applySegment(g)}
                  {...hoverPrefetchProps(activeSegment !== g.id ? `rl-seg:${view}:${g.id}` : null, () => prefetchRecordList?.(view, { filters: segFilters, q, sort: sort?.key, direction: sort?.direction, offset: 0, facets: false }))}
                  data-testid={`quick-filter-${g.id}`}
                  className={cn("h-6.5 whitespace-nowrap rounded px-2.5 text-[12px] font-medium transition-colors cursor-pointer", activeSegment === g.id ? "bg-surface-2 text-fg" : "text-muted hover:text-fg")}>
                  {g.label}
                </button>
                );
              })}
            </div>
          )}
          {!segments && hasQuickFilter && (
            <div
              role="group"
              aria-label="Quick filter"
              data-testid="record-quick-filter"
              className="inline-flex h-8 items-center rounded-md border border-border bg-bg p-0.5"
            >
              {(["all", "open", "late"] as const).map((mode) => {
                const label = mode === "all" ? "All" : mode === "open" ? "Open" : "Late";
                const isActive = activeQuickMode === mode;
                return (
                  <button
                    key={mode}
                    type="button"
                    aria-pressed={isActive}
                    onClick={() => applyQuickFilter(mode)}
                    data-testid={`quick-filter-${mode}`}
                    className={cn(
                      "h-6.5 whitespace-nowrap rounded px-2.5 text-[12px] font-medium transition-colors cursor-pointer",
                      isActive ? "bg-surface-2 text-fg" : "text-muted hover:text-fg",
                    )}
                  >
                    {label}
                  </button>
                );
              })}
            </div>
          )}

          {shown.searchable && !controlledSearch && (
            <label className="inline-flex items-center gap-1.5 text-[12px] font-medium text-muted">
              <span className="sr-only">Search this list</span>
              <span className="relative inline-block w-64 max-w-full">
                <Search className="pointer-events-none absolute left-2.5 top-1/2 size-3.5 -translate-y-1/2 text-faint" aria-hidden />
                <input
                  type="search"
                  placeholder={searchHint ?? "Search this list"}
                  value={text}
                  onChange={(e) => setText(e.target.value)}
                  onKeyDown={(e) => {
                    if (e.key === "Escape" && text) {
                      e.preventDefault();
                      setText("");
                    }
                  }}
                  maxLength={80}
                  autoComplete="off"
                  spellCheck={false}
                  className="h-8 w-full rounded-md border border-border bg-surface pl-8 pr-7 text-[12.5px] font-normal text-fg placeholder:text-faint outline-none transition-colors hover:border-border-strong focus-visible:border-border-strong"
                />
                {text && (
                  <button
                    type="button"
                    onClick={() => setText("")}
                    aria-label="Clear search"
                    className="absolute right-1.5 top-1/2 inline-flex size-5 -translate-y-1/2 cursor-pointer items-center justify-center rounded text-muted transition-colors hover:bg-hover hover:text-fg"
                  >
                    <X className="size-3" aria-hidden />
                  </button>
                )}
              </span>
            </label>
          )}

          {choices.map((f) => (
            <label key={f.key} className="inline-flex items-center gap-1.5 text-[12px] font-medium text-muted">
              <span>{f.label}</span>
              <span className="relative inline-block">
                <select
                  aria-label={f.label}
                  className="h-8 appearance-none cursor-pointer rounded-md border border-border bg-surface pl-2.5 pr-7 text-[12.5px] font-normal text-fg outline-none transition-colors hover:border-border-strong focus-visible:border-border-strong"
                  value={filters[f.key] ?? ""}
                  onChange={(e) => {
                    setPage(0);
                    setClientQuickMode("all");
                    setFilters((cur) => ({ ...cur, [f.key]: e.target.value }));
                  }}
                >
                  {(f.options ?? []).map((o) => {
                    const optLabel =
                      f.key === "verdict" && o.value
                        ? (formatVerdict(o.value)?.label ?? o.label)
                        : f.key === "status" && o.value
                          ? formatStatusLabel(o.label)
                          : o.label;
                    return (
                      <option key={o.value} value={o.value} className="bg-raised text-fg">
                        {optLabel}
                        {o.count != null ? ` (${group(o.count)})` : ""}
                      </option>
                    );
                  })}
                </select>
                <ChevronDown className="pointer-events-none absolute right-2 top-1/2 size-3.5 -translate-y-1/2 text-muted" aria-hidden />
              </span>
            </label>
          ))}

          {narrowed && (
            <button
              type="button"
              onClick={clearAll}
              className="h-8 cursor-pointer rounded-md px-2 text-[12.5px] font-medium text-accent transition-colors hover:bg-hover hover:underline"
            >
              Clear
            </button>
          )}
        </div>

        <div className="ml-auto flex flex-wrap items-center gap-2">
          {shown && rows.length > 0 && (() => {
            const prettyTitle = view.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
            return (
              <ExcelExportButton title={prettyTitle} label="Export to Excel" className="rl-cols inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-medium"
                req={() => { const vis = shown.table.columns.map((_, i) => i).filter((i) => visible(i)); return { title: prettyTitle, tables: [{ title: prettyTitle, columns: vis.map((i) => shown.table.columns[i]), rows: rows.map((r) => vis.map((i) => String(r[i]?.text ?? r[i]?.number ?? (r[i]?.money ? `${r[i]!.money!.amount} ${r[i]!.money!.currency}` : "")))), sql: null, as_of: null, total_rows: rows.length, records: rows.length, truncated: false }] }; }} />
            );
          })()}
          {shown && shown.table.columns.length > 2 && (
            <DropdownMenu.Root>
              <DropdownMenu.Trigger asChild>
                <button type="button" className="rl-cols inline-flex h-8 items-center gap-1.5 rounded-lg px-2.5 text-[13px] font-medium" data-testid="record-list-columns"><Columns3 className="size-4" aria-hidden />Columns<span className="text-faint tabular-nums">{shown.table.columns.filter((_, i) => visible(i)).length}/{shown.table.columns.length}</span></button>
              </DropdownMenu.Trigger>
              <DropdownMenu.Portal>
                <DropdownMenu.Content data-dir="w" align="end" sideOffset={6} className="wn glass menu z-50 max-h-[60vh] min-w-[240px] overflow-y-auto rounded-[14px] p-1.5">
                  {shown.table.columns.map((c, i) => (
                    <DropdownMenu.CheckboxItem key={`${columnKeys[i] ?? c}-${i}`} checked={visible(i)} disabled={i === 0} onSelect={(e) => e.preventDefault()} onCheckedChange={(v) => setCol(i, !!v)} className="flex h-9 cursor-pointer items-center gap-2.5 rounded-[9px] px-2.5 text-[14px] outline-none data-[highlighted]:bg-[var(--w-select)] data-[disabled]:opacity-50">
                      <span className="grid size-4 place-items-center">{visible(i) && <Check className="size-4" />}</span>{displayColumnLabel(c)}{autoHidden.has(i) && <span className="ml-auto text-[12px] text-faint">{rows.every((r) => isEmpty(r[i])) ? "empty here" : "repeats"}</span>}
                    </DropdownMenu.CheckboxItem>
                  ))}
                </DropdownMenu.Content>
              </DropdownMenu.Portal>
            </DropdownMenu.Root>
          )}
          <p className="shrink-0 whitespace-nowrap text-[12px] tabular-nums text-faint" data-testid="record-list-total">
            {shown.total === 0
              ? "Nothing to show"
              : clientQuickMode !== "all"
                ? `${group(rows.length)} matching on this page (${group(shown.total)} total)`
                : `${group(first)} to ${group(last)} of ${group(shown.total)} ${shown.total === 1 ? "record" : "records"}`}
          </p>
        </div>
      </div>

      {/* Linear-Style Operational Data Grid */}
      {rows.length === 0 ? (
        <div className="flex flex-wrap items-center gap-3 border-t border-border/80 py-6">
          <p className="text-[13px] text-muted" data-testid="record-list-empty">
            {narrowed ? "No record matches these filters." : "Nothing on record here that you can see."}
          </p>
          {narrowed && (
            <button
              type="button"
              onClick={clearAll}
              className="cursor-pointer rounded-md border border-border bg-bg px-2.5 py-1 text-[12px] font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover"
            >
              Reset filters
            </button>
          )}
        </div>
      ) : (
        <div className="min-w-0 max-w-full overflow-x-auto border-y border-border/80">
          <table className="rl-table w-full border-collapse text-[12.5px]">
            <thead className="sticky top-0 z-[1] bg-bg">
              <tr className="border-b border-border text-left text-[11.5px] text-faint">
                <th scope="col" className="w-8 py-2 pr-2"><input type="checkbox" className="check" aria-label="Select every row on this page" checked={rows.length > 0 && picked.size === rows.length} onChange={(e) => setPicked(e.target.checked ? new Set(rows.map((_, k) => k)) : new Set())} /></th>
                {shown.table.columns.map((c, i) => {
                  if (!visible(i)) return null;
                  const on = columnKeys[i] === active;
                  const numeric = rows.some((r) => r[i]?.money || r[i]?.number);
                  return (
                    <th
                      key={`${columnKeys[i] ?? c}-${i}`}
                      scope="col"
                      aria-sort={on ? (direction === "asc" ? "ascending" : "descending") : "none"}
                      className={cn("py-2 pr-4 last:pr-0 font-medium whitespace-nowrap", numeric && "text-right")}
                    >
                      <button
                        type="button"
                        onClick={() => choose(i)}
                        className={cn(
                          "inline-flex cursor-pointer items-center gap-1.5 whitespace-nowrap rounded px-0.5 transition-colors hover:text-fg",
                          on && "text-fg",
                        )}
                      >
                        <ColIcon k={columnKeys[i] ?? ""} cells={rows.map((r) => r[i])} />
                        {displayColumnLabel(c)}
                        {on && (direction === "asc" ? <ArrowUp className="size-3" aria-hidden /> : <ArrowDown className="size-3" aria-hidden />)}
                      </button>
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody className="divide-y divide-border/50">
              {rows.map((r, j) => {
                const open = safeHref(r.find((c) => c.href)?.href);
                const rowVerdictRaw = verdictColIdx >= 0 ? (r[verdictColIdx]?.text ?? "").trim().toLowerCase() : "";
                const rowStatusRaw = statusColIdx >= 0 ? (r[statusColIdx]?.text ?? "").trim().toLowerCase() : "";
                const rowIsNonLate =
                  NON_LATE_VERDICTS.has(rowVerdictRaw) ||
                  ["closed", "cancelled", "canceled", "completed", "received", "void"].includes(rowStatusRaw);

                return (
                  <tr
                    key={`${shown.offset}-${j}`}
                    className={cn("transition-colors", open && "cursor-pointer hover:bg-hover/70")}
                    {...hoverPrefetchProps(open ? `rl-row:${open}` : null, () => prefetchRecordHref?.(open))}
                    onClick={(e) => {
                      if (!open) return;
                      persistBeforeLeave();
                      if (!(e.target as HTMLElement).closest("a,button")) router.push(open);
                    }}
                  >
                    <td className="w-8 py-2 pr-2 align-middle" onClick={(e) => e.stopPropagation()}><input type="checkbox" className="check" aria-label={`Select ${r[0]?.text ?? "row"}`} checked={picked.has(j)} onChange={() => setPicked((p) => { const n = new Set(p); if (n.has(j)) n.delete(j); else n.add(j); return n; })} /></td>
                    {r.map((c, i) => {
                      if (!visible(i)) return null;
                      const colKey = shown.column_keys[i] ?? "";
                      const numeric = rows.some((x) => x[i]?.money || x[i]?.number);
                      const verdict = colKey === "verdict" && c.text && !c.hidden && !c.href && !/^unknown$/i.test(c.text.trim()) ? formatVerdict(c.text) : null;
                      // why the value reads as it does (a status's reason, a BC pilot order), from the server in words
                      const why = c.why && !c.hidden ? (
                        <span className="block max-w-[220px] whitespace-normal text-[11px] leading-4 font-normal text-faint" title={c.why} data-testid="cell-why">
                          {c.why}
                        </span>
                      ) : null;
                      if (colKey === "verdict" && /^unknown$/i.test((c.text ?? "").trim()))
                        return (
                          <td key={i} className="py-2 pr-4 align-middle">
                            <span className="text-muted" aria-label="Not judged">Not judged</span>
                            {why}
                          </td>
                        );
                      const isStatus = colKey === "status" && c.text && !c.hidden && !c.href;
                      const isDaysLate = colKey === "days_late";

                      // Suppress noisy/stale days_late values on closed/nothing_outstanding/stale orders
                      const mutedZeroDays =
                        isDaysLate &&
                        !c.hidden &&
                        (rowIsNonLate || String(c.number ?? c.text ?? "").trim() === "0");

                      return (
                        <td
                          key={i}
                          className={cn("py-2 pr-4 last:pr-0 align-middle whitespace-nowrap tabular-nums", numeric && "text-right")}
                        >
                          {isEmpty(c) || mutedZeroDays ? (
                            <span className="rl-blank" aria-label="none" />
                          ) : verdict ? (
                            <span
                              className={cn("inline-flex max-w-[22ch] items-center gap-1.5 truncate", verdict.tone)}
                              title={verdict.title ?? c.text ?? undefined}
                            >
                              {verdict.dot && <span className={cn("size-1.5 shrink-0 rounded-[999px]", verdict.dot)} aria-hidden />}
                              <span className="truncate">{verdict.label}</span>
                            </span>
                          ) : isStatus ? (() => {
                            const statusKey = (c.text ?? "").trim().toLowerCase().replace(/[^a-z]+/g, "-");
                            const isClosedBadge = CLOSED_STATUS_KEYS.has(statusKey);
                            return (
                              <span
                                className={
                                  isClosedBadge
                                    ? "inline-flex h-[22px] max-w-[20ch] items-center truncate whitespace-nowrap rounded-[6px] bg-[var(--w-green-tint,rgba(22,163,74,0.1))] px-2 text-[12px] font-medium text-[var(--w-green,#15803d)]"
                                    : cn("status-pill block max-w-[20ch] truncate whitespace-nowrap", statusTone(c.text ?? ""))
                                }
                                data-s={statusKey}
                                title={formatStatusLabel(c.text ?? "") || undefined}
                              >
                                {formatStatusLabel(c.text ?? "")}
                              </span>
                            );
                          })() : null}
                          {(isStatus || verdict) && !(isEmpty(c) || mutedZeroDays) && why}
                          {verdict || isStatus || isEmpty(c) || mutedZeroDays ? null : (
                            colKey === "on_hold" && /^(yes|true)$/i.test((c.text ?? "").trim()) ? (() => {
                              // the source marks every batch not yet released "on hold": that is a hold only on a batch
                              // that was made; a cancelled one has none, and one not made yet is just not made yet
                              const st = (statusColIdx >= 0 ? r[statusColIdx]?.text ?? "" : "").trim().toLowerCase();
                              if (/cancel|void/.test(st)) return <span className="text-faint" aria-label="none">-</span>;
                              if (/allocat|generat|plan|commit|draft/.test(st)) return <span className="text-[13px] text-muted whitespace-nowrap" title="Not made yet, so not released">Not made yet</span>;
                              return <span className="status-pill block max-w-[24ch] truncate whitespace-nowrap" data-s="on-hold" title="Made and on quality hold">On hold</span>;
                            })() : (() => {
                              const visibleCount = shown.table.columns.filter((_, idx) => visible(idx)).length;
                              const isWideName = WIDE_NAME_COL.test(colKey) || /(?:_name|description|title)$/i.test(colKey);
                              const widthClass = isWideName
                                ? (visibleCount <= 6 ? "max-w-[44ch]" : "max-w-[34ch]")
                                : "max-w-[24ch]";
                              return (
                                <span className={cn("block overflow-hidden truncate", widthClass)} title={c.text ?? undefined}>
                                  <Cell c={c} numeric={numeric} fixedCents />
                                </span>
                              );
                            })()
                          )}
                          {colKey === "on_hand" && !(isEmpty(c) || mutedZeroDays) && why}
                        </td>
                      );
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {rows.length > 0 && (() => {
        const vis = shown.table.columns.map((_, i) => i).filter((i) => visible(i));
        const target = picked.size ? rows.filter((_, k) => picked.has(k)) : rows;
        // money on the rows shown, per currency (never one sum across currencies; never sum unrelated unit prices/rates)
        const sums = vis.flatMap((i) => {
          const ck = shown.column_keys[i] ?? "";
          const colLabel = shown.table.columns[i] ?? "";
          if (UNIT_RATE_COL.test(ck) || /\b(?:unit\s*price|unit\s*cost|price\s*per|cost\s*per|rate)\b/i.test(colLabel)) {
            return [];
          }
          const per = new Map<string, number>();
          for (const r of target) {
            const m = r[i]?.money;
            if (m && Number.isFinite(Number(m.amount))) {
              const prev = per.get(m.currency) ?? 0;
              per.set(m.currency, Math.round((prev + Number(m.amount)) * 100) / 100);
            }
          }
          return [...per.entries()].map(([cur, v]) => `${colLabel} ${v.toLocaleString("en-CA", { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ${cur}`);
        });
        const label = (r: BizCell[]) => String(r[0]?.text ?? "").trim();
        const title = `${view.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase())}${picked.size ? `, ${picked.size} selected` : ""}`;
        return (
          <div className="rl-foot" data-testid="record-list-footer">
            <span className="tabular-nums">{picked.size ? `${picked.size} selected` : shown.total > rows.length ? `${group(first)} to ${group(last)} of ${group(shown.total)}` : `${rows.length} on this page`}{sums.length ? ` · ${sums.slice(0, 3).join(" · ")}` : ""}</span>
            <span className="ml-auto flex flex-wrap items-center gap-1.5">
              {picked.size > 0 && (
                <>
                  <button
                    type="button"
                    className="rl-act"
                    onClick={() => {
                      const selectedLabels = target.map(label).filter(Boolean).slice(0, 20);
                      const question = `What is the status of ${selectedLabels.join(", ")}, and what needs doing?`;
                      const viewTitle = shown.title || view.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
                      const summaryRows = target.slice(0, 20).map((r) =>
                        vis
                          .slice(0, 5)
                          .map((i) => {
                            const cell = r[i];
                            const val =
                              cell?.text ??
                              (cell?.number != null
                                ? String(cell.number)
                                : cell?.money
                                  ? `${cell.money.amount} ${cell.money.currency}`
                                  : cell?.day ?? "");
                            return val ? `${shown.table.columns[i]}: ${val}` : "";
                          })
                          .filter(Boolean)
                          .join(" | "),
                      );
                      const linkedRecords = target
                        .map((r) => {
                          const href = r.find((c) => c.href)?.href ?? "";
                          const m = /^\/object\/([^/]+)\/([^/?#]+)/.exec(href);
                          const lbl = label(r);
                          if (!m || !lbl) return null;
                          return {
                            type: decodeURIComponent(m[1]),
                            object_id: decodeURIComponent(m[2]),
                            label: lbl,
                          };
                        })
                        .filter((x): x is { type: string; object_id: string; label: string } => x !== null)
                        .slice(0, 12);
                      const port = portToAsk({
                        kind: "record",
                        title: `${picked.size} selected ${viewTitle.toLowerCase()}`,
                        subtitle:
                          selectedLabels.slice(0, 4).join(", ") +
                          (selectedLabels.length > 4 ? ` (+${selectedLabels.length - 4} more)` : ""),
                        backHref:
                          typeof window !== "undefined"
                            ? `${window.location.pathname}${window.location.search}`
                            : "/",
                        backLabel: viewTitle,
                        metadata: [
                          { label: "List", value: viewTitle },
                          { label: "Selected", value: String(picked.size) },
                          ...(sums.length ? [{ label: "Totals", value: sums.slice(0, 2).join(" · ") }] : []),
                        ],
                        summaryMarkdown:
                          summaryRows.length > 0 ? summaryRows.map((line) => `- ${line}`).join("\n") : undefined,
                        linkedRecords,
                        suggestedPrompts: [
                          question,
                          `Compare due dates, risks, and blockers across these ${picked.size} records`,
                          `Which of these ${picked.size} records need follow-up first?`,
                        ],
                        prefillPrompt: question,
                      });
                      router.push(askPortHref(port.id));
                    }}
                  >
                    <MessageSquareText className="size-4" aria-hidden />
                    Ask about these
                  </button>
                  <button type="button" className="rl-act" disabled={handing === "busy"} onClick={async () => { if (!window.confirm(ASSIST_JOB_CONFIRM)) return; setHanding("busy"); try { await requestAssistJob(`Look at these records and prepare what needs doing: ${target.map(label).filter(Boolean).slice(0, 40).join(", ")}`); setHanding("done"); } catch { setHanding("failed"); } }}><Workflow className="size-4" aria-hidden />{handing === "busy" ? "Handing over..." : handing === "done" ? "Assist is on it" : handing === "failed" ? "Try again" : "Hand to Assist"}</button>
                  {handing === "done" && (
                    <Link prefetch={false} href="/assist?tab=working" className="ml-1 text-[12px] font-medium text-accent hover:underline">
                      Open Assist
                    </Link>
                  )}
                </>
              )}
              {picked.size > 0 && <ExcelExportButton title={title} label="Export selected" className="rl-act"
                req={() => ({ title, tables: [{ title, columns: vis.map((i) => shown.table.columns[i]), rows: target.map((r) => vis.map((i) => String(r[i]?.text ?? r[i]?.number ?? (r[i]?.money ? `${r[i]!.money!.amount} ${r[i]!.money!.currency}` : "")))), sql: null, as_of: null, total_rows: target.length, records: target.length, truncated: false }] })} />}
            </span>
          </div>
        );
      })()}

      {(page > 0 || shown.more) && (
        <nav aria-label="Pages" className="flex items-center gap-2 text-[12px]">
          <button
            type="button"
            disabled={busy || page === 0}
            onClick={() => setPage((n) => n - 1)}
            {...hoverPrefetchProps(!busy && page > 0 ? `rl-pg:${view}:${page - 1}` : null, () => prefetchRecordList?.(view, { filters, q, sort: sort?.key, direction: sort?.direction, offset: (page - 1) * PAGE, facets: false }))}
            className="inline-flex h-7 cursor-pointer items-center rounded-md border border-border bg-bg px-2.5 font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover disabled:cursor-not-allowed disabled:bg-surface disabled:text-muted disabled:opacity-75"
          >
            Previous
          </button>
          <span className="px-1.5 tabular-nums text-muted">
            Page {page + 1} of {totalPages}
          </span>
          <button
            type="button"
            disabled={busy || !shown.more}
            onClick={() => setPage((n) => n + 1)}
            {...hoverPrefetchProps(!busy && shown.more ? `rl-pg:${view}:${page + 1}` : null, () => prefetchRecordList?.(view, { filters, q, sort: sort?.key, direction: sort?.direction, offset: (page + 1) * PAGE, facets: false }))}
            className="inline-flex h-7 cursor-pointer items-center rounded-md border border-border bg-bg px-2.5 font-medium text-fg transition-colors hover:border-border-strong hover:bg-hover disabled:cursor-not-allowed disabled:bg-surface disabled:text-muted disabled:opacity-75"
          >
            Next
          </button>
        </nav>
      )}
    </section>
  );
}

/** A column's type, shown as a small icon before its name (dates, money, numbers, states, people,
 *  companies, record links, text), read from the cells the column actually holds. */
function ColIcon({ k, cells }: { k: string; cells: (BizCell | undefined)[] }) {
  const has = (f: (c: BizCell) => unknown) => cells.some((c) => c && f(c));
  const cls = "size-3.5 shrink-0 opacity-70";
  if (/(^|_)(status|verdict|stage|state)$/.test(k)) return <CircleDot className={cls} aria-hidden />;
  if (has((c) => c.money)) return <CircleDollarSign className={cls} aria-hidden />;
  if (has((c) => c.day)) return <Calendar className={cls} aria-hidden />;
  if (has((c) => c.number)) return <Hash className={cls} aria-hidden />;
  if (has((c) => c.href)) return <FileText className={cls} aria-hidden />;
  if (/(supplier|customer|vendor|company|carrier|account)/.test(k)) return <Building2 className={cls} aria-hidden />;
  if (/(owner|buyer|person|contact|rep|by|assignee)$/.test(k)) return <UserRound className={cls} aria-hidden />;
  return <Type className={cls} aria-hidden />;
}
