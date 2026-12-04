"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Calculator, Plus, RefreshCw, Search, Sparkles } from "@/lib/icons";
import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Button } from "@/components/ui/button";
import { ErrorNotice } from "@/components/ui/notice";
import { Toolbar } from "@/components/ui/toolbar";
import { cn } from "@/lib/cn";
import { formatDate } from "@/lib/format";
import { onViewingAs, viewingAs } from "@/lib/view-as";
import { QuoteCreateForm } from "./quote-create-form";
import { QuoteDetail } from "./quote-detail";
import { getQuote, listQuotes, quoteErrorText } from "./quotes-api";
import {
  computeExactTotal,
  formatQuoteMoney,
  type QuoteChangeRecord,
  type QuoteFinishResponse,
  type QuoteListItem,
  type QuoteViewResponse,
} from "./quotes-types";

type StatusFilter = "all" | "draft" | "finished";

const ASK_QUOTE_HREF = `/ask?q=${encodeURIComponent("Draft a customer quote")}`;

function listItemFromView(view: QuoteViewResponse): QuoteListItem {
  return {
    id: view.draft.id,
    customer: view.draft.customer?.name ?? null,
    product: view.draft.product?.name ?? null,
    status: view.draft.status,
    version: view.draft.version,
    updated_at: view.draft.updated_at ?? null,
    headline: view.headline,
  };
}

export function QuotesWorkspace() {
  const searchParams = useSearchParams();
  const requestedId = searchParams?.get("id") ?? null;

  const [items, setItems] = useState<QuoteListItem[]>([]);
  const [listLoading, setListLoading] = useState(true);
  const [listError, setListError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all");
  const [query, setQuery] = useState("");

  const [selectedId, setSelectedId] = useState<string | null>(requestedId);
  const [creating, setCreating] = useState(false);

  const [detailCache, setDetailCache] = useState<Record<string, QuoteViewResponse>>({});
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailError, setDetailError] = useState<string | null>(null);

  const [lastChanges, setLastChanges] = useState<Record<string, QuoteChangeRecord | null>>({});
  const [liveFinishes, setLiveFinishes] = useState<Record<string, QuoteFinishResponse | null>>({});

  const selectedIdRef = useRef<string | null>(selectedId);
  selectedIdRef.current = selectedId;
  const detailSeqRef = useRef(0);
  const detailAbortRef = useRef<AbortController | null>(null);

  const [vaKey, setVaKey] = useState<string>(() => viewingAs()?.key ?? "");
  useEffect(() => {
    setVaKey(viewingAs()?.key ?? "");
    return onViewingAs(() => setVaKey(viewingAs()?.key ?? ""));
  }, []);

  const loadList = useCallback(async (signal?: AbortSignal) => {
    setListLoading(true);
    setListError(null);
    try {
      const res = await listQuotes(signal);
      if (signal?.aborted) return;
      const rows = Array.isArray(res.items) ? res.items : [];
      setItems(rows);
      setSelectedId((prev) => {
        if (prev && rows.some((r) => r.id === prev)) return prev;
        if (requestedId && rows.some((r) => r.id === requestedId)) return requestedId;
        return rows[0]?.id ?? null;
      });
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      setItems([]);
      setSelectedId(null);
      setListError(quoteErrorText(err));
    } finally {
      if (!signal?.aborted) setListLoading(false);
    }
  }, [requestedId]);

  const prevVaKeyRef = useRef<string>(vaKey);
  useEffect(() => {
    if (prevVaKeyRef.current !== vaKey) {
      prevVaKeyRef.current = vaKey;
      detailAbortRef.current?.abort();
      detailSeqRef.current += 1;
      setItems([]);
      setDetailCache({});
      setLastChanges({});
      setLiveFinishes({});
      setSelectedId(null);
      setCreating(false);
      setListError(null);
      setDetailError(null);
      setDetailLoading(false);
    }
    if (vaKey) {
      detailAbortRef.current?.abort();
      detailSeqRef.current += 1;
      setItems([]);
      setDetailCache({});
      setLastChanges({});
      setLiveFinishes({});
      setSelectedId(null);
      setCreating(false);
      setListError(null);
      setDetailError(null);
      setDetailLoading(false);
      setListLoading(false);
      return;
    }
    const ctl = new AbortController();
    void loadList(ctl.signal);
    return () => ctl.abort();
  }, [loadList, vaKey]);

  const loadDetail = useCallback(async (draftId: string) => {
    detailAbortRef.current?.abort();
    const ctl = new AbortController();
    detailAbortRef.current = ctl;
    const seq = ++detailSeqRef.current;
    setDetailLoading(true);
    setDetailError(null);
    try {
      const res = await getQuote(draftId, ctl.signal);
      if (ctl.signal.aborted || detailSeqRef.current !== seq) return;
      setDetailCache((prev) => ({ ...prev, [draftId]: res }));
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      if (ctl.signal.aborted || detailSeqRef.current !== seq) return;
      setDetailError(quoteErrorText(err));
    } finally {
      if (!ctl.signal.aborted && detailSeqRef.current === seq) {
        setDetailLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    if (vaKey || !selectedId || creating) {
      detailAbortRef.current?.abort();
      detailSeqRef.current += 1;
      setDetailLoading(false);
      return;
    }
    if (detailCache[selectedId]) {
      detailAbortRef.current?.abort();
      detailSeqRef.current += 1;
      setDetailLoading(false);
      setDetailError(null);
      return;
    }
    void loadDetail(selectedId);
    return () => {
      detailAbortRef.current?.abort();
      detailSeqRef.current += 1;
    };
  }, [vaKey, selectedId, creating, detailCache, loadDetail]);

  const counts = useMemo(() => {
    let draft = 0;
    let finished = 0;
    for (const item of items) {
      if (item.status === "finished") finished += 1;
      else draft += 1;
    }
    return { all: items.length, draft, finished };
  }, [items]);

  const filteredItems = useMemo(() => {
    const q = query.trim().toLowerCase();
    return items.filter((item) => {
      if (statusFilter === "draft" && item.status === "finished") return false;
      if (statusFilter === "finished" && item.status !== "finished") return false;
      if (!q) return true;
      const hay = `${item.customer ?? ""} ${item.product ?? ""} ${item.id}`.toLowerCase();
      return hay.includes(q);
    });
  }, [items, statusFilter, query]);

  const activeView = selectedId ? detailCache[selectedId] ?? null : null;

  const handleCreated = (created: QuoteViewResponse) => {
    const row = listItemFromView(created);
    setItems((prev) => [row, ...prev.filter((r) => r.id !== row.id)]);
    setDetailCache((prev) => ({ ...prev, [row.id]: created }));
    setLastChanges((prev) => ({ ...prev, [row.id]: null }));
    setLiveFinishes((prev) => ({ ...prev, [row.id]: null }));
    setSelectedId(row.id);
    setCreating(false);
    setDetailError(null);
  };

  const handleUpdated = (next: QuoteViewResponse, change?: QuoteChangeRecord) => {
    const row = listItemFromView(next);
    setItems((prev) => [row, ...prev.filter((r) => r.id !== row.id)]);
    setDetailCache((prev) => ({ ...prev, [row.id]: next }));
    if (change) {
      setLastChanges((prev) => ({ ...prev, [row.id]: change }));
    }
  };

  const handleFinished = (res: QuoteFinishResponse) => {
    const id = res.draft_id;
    setLiveFinishes((prev) => ({ ...prev, [id]: res }));
    setItems((prev) =>
      prev.map((r) => (r.id === id ? { ...r, status: "finished" } : r)),
    );
    setDetailCache((prev) => {
      const existing = prev[id];
      if (!existing) return prev;
      return {
        ...prev,
        [id]: {
          ...existing,
          draft: {
            ...existing.draft,
            status: "finished",
            finish: {
              quote_number: res.quote_number,
              valid_until: res.valid_until,
              document: res.document,
              email: res.email,
              bc: res.bc,
              sage: res.sage,
              record: res.record,
            },
          },
        },
      };
    });
  };

  const handleRefresh = () => {
    if (vaKey) return;
    void loadList();
    const cur = selectedIdRef.current;
    if (cur && !creating) {
      void loadDetail(cur);
    }
  };

  return (
    <div className="flex min-h-0 flex-1 flex-col bg-bg" data-testid="quotes-page">
      <Toolbar
        heading
        title="Quotes"
        actions={
          vaKey ? undefined : (
            <div className="flex items-center gap-1.5">
              <Link
                href={ASK_QUOTE_HREF}
                className="hidden h-7 items-center gap-1.5 rounded-md px-2.5 text-[12.5px] font-medium text-muted transition-colors hover:bg-hover hover:text-fg sm:inline-flex"
              >
                <Sparkles className="size-3.5" aria-hidden />
                Draft in Ask
              </Link>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                onClick={handleRefresh}
                aria-label="Refresh quotes"
                title="Refresh quotes"
              >
                <RefreshCw className={cn("size-3.5", listLoading && "animate-spin")} aria-hidden />
              </Button>
              <Button
                type="button"
                variant="primary"
                size="sm"
                data-testid="quotes-new-btn"
                onClick={() => setCreating(true)}
              >
                <Plus className="size-3.5" aria-hidden />
                New quote
              </Button>
            </div>
          )
        }
      />

      <div className="mx-auto w-full max-w-[1440px] flex-1 px-4 py-4 sm:px-6">
        {vaKey ? (
          <section
            className="mx-auto mt-6 max-w-[600px] rounded-[16px] border border-border bg-bg p-8 text-center shadow-[var(--w-shadow-card)] space-y-3"
            data-testid="quotes-view-as-notice"
          >
            <div className="mx-auto inline-flex size-11 items-center justify-center rounded-xl bg-surface text-muted">
              <Calculator className="size-5" aria-hidden />
            </div>
            <h2 className="text-[17px] font-semibold tracking-[-0.015em] text-fg">
              Quotes are unavailable while viewing as someone else
            </h2>
            <p className="text-[13.5px] leading-6 text-muted">
              Draft and finished quotes are private to your own workspace and read-only checks do not load them under View as. Exit View as to inspect or create quotes.
            </p>
          </section>
        ) : (
          <>
        {listError && (
          <div className="mb-4">
            <ErrorNotice message={listError} onRetry={() => void loadList()} />
          </div>
        )}

        {listLoading && items.length === 0 ? (
          <div className="grid grid-cols-1 gap-5 lg:grid-cols-[340px_minmax(0,1fr)]" data-testid="quotes-loading">
            <div className="space-y-2.5">
              {[0, 1, 2].map((i) => (
                <div key={i} className="h-24 rounded-[12px] border border-border bg-surface/70" />
              ))}
            </div>
            <div className="h-72 rounded-[14px] border border-border bg-surface/50" />
          </div>
        ) : items.length === 0 && !creating ? (
          <section
            className="mx-auto mt-6 max-w-[600px] rounded-[16px] border border-border bg-bg p-8 text-center shadow-[var(--w-shadow-card)] space-y-4"
            data-testid="quotes-empty-state"
          >
            <div className="mx-auto inline-flex size-11 items-center justify-center rounded-xl bg-[var(--w-green-tint)] text-[var(--w-green)]">
              <Calculator className="size-5" aria-hidden />
            </div>
            <div className="space-y-1.5">
              <h2 className="text-[17px] font-semibold tracking-[-0.015em] text-fg">
                No draft quotes yet
              </h2>
              <p className="text-[13.5px] leading-6 text-muted">
                Start a customer quote to pull the newest manufacturing bill of materials, component purchase prices, customer invoice history, and exchange rate. Tune margin, tiers, and fixed costs before generating the PDF and prepared cards.
              </p>
            </div>
            <div className="flex flex-wrap items-center justify-center gap-2.5 pt-2">
              <Button
                type="button"
                variant="primary"
                size="md"
                data-testid="quotes-empty-new-btn"
                onClick={() => setCreating(true)}
              >
                <Plus className="size-4" aria-hidden />
                New quote
              </Button>
              <Link
                href={ASK_QUOTE_HREF}
                data-testid="quotes-empty-ask-link"
                className="inline-flex h-8 items-center gap-1.5 rounded-md border border-border-strong bg-bg px-3 text-[13px] font-medium text-fg transition-colors hover:bg-hover"
              >
                <Sparkles className="size-3.5 text-muted" aria-hidden />
                Draft in Ask
              </Link>
            </div>
          </section>
        ) : (
          <div className="grid grid-cols-1 items-start gap-5 lg:grid-cols-[340px_minmax(0,1fr)]">
            {/* Left Rail: Quotes List */}
            <aside
              className="rounded-[14px] border border-border bg-bg p-3 shadow-[var(--w-shadow-card)] space-y-3"
              aria-label="Draft and finished quotes"
              data-testid="quotes-list-rail"
            >
              <div className="flex items-center gap-1 rounded-[10px] bg-surface p-1" role="tablist" aria-label="Filter quotes by status">
                {(
                  [
                    { id: "all", label: "All", count: counts.all },
                    { id: "draft", label: "Draft", count: counts.draft },
                    { id: "finished", label: "Finished", count: counts.finished },
                  ] as const
                ).map((tab) => (
                  <button
                    key={tab.id}
                    type="button"
                    role="tab"
                    aria-selected={statusFilter === tab.id}
                    data-testid={`quotes-filter-${tab.id}`}
                    onClick={() => setStatusFilter(tab.id)}
                    className={cn(
                      "flex h-7 flex-1 items-center justify-center gap-1.5 rounded-[7px] px-2 text-[12px] font-medium transition-colors cursor-pointer",
                      statusFilter === tab.id
                        ? "bg-bg text-fg shadow-xs"
                        : "text-muted hover:text-fg",
                    )}
                  >
                    <span>{tab.label}</span>
                    <span className="text-[11px] tabular-nums text-muted">{tab.count}</span>
                  </button>
                ))}
              </div>

              <div className="relative">
                <Search className="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted" aria-hidden />
                <input
                  type="search"
                  value={query}
                  onChange={(e) => setQuery(e.target.value)}
                  placeholder="Filter by customer or product..."
                  aria-label="Filter quotes"
                  className="h-8 w-full rounded-lg border border-border bg-surface pr-2.5 pl-8 text-[12.5px] text-fg outline-none placeholder:text-muted focus:border-[var(--w-accent)]"
                />
              </div>

              {filteredItems.length === 0 ? (
                <p className="px-2 py-6 text-center text-[12.5px] text-muted">
                  No quotes match this filter.
                </p>
              ) : (
                <ul className="max-h-[calc(100dvh-230px)] space-y-1.5 overflow-y-auto pr-0.5" data-testid="quotes-list">
                  {filteredItems.map((item) => {
                    const active = !creating && item.id === selectedId;
                    const cached = detailCache[item.id];
                    const itemCurrency = cached?.draft.quote_currency ?? null;
                    const tierTotal =
                      cached?.figures.options
                        .find((o) => o.id === cached.draft.selected)
                        ?.tiers[0]?.[itemCurrency === "USD" ? "revenue_usd" : "revenue_cad"] ??
                      computeExactTotal(item.headline?.price, item.headline?.quantity);
                    const isFinished = item.status === "finished";
                    return (
                      <li key={item.id}>
                        <button
                          type="button"
                          onClick={() => {
                            setCreating(false);
                            setSelectedId(item.id);
                          }}
                          data-testid={`quote-row-${item.id}`}
                          aria-current={active ? "true" : undefined}
                          className={cn(
                            "w-full rounded-[11px] border px-3 py-2.5 text-left transition-colors cursor-pointer space-y-1.5",
                            active
                              ? "border-[var(--w-accent)] bg-[var(--w-accent-tint)]/35"
                              : "border-transparent bg-surface/50 hover:border-border hover:bg-hover",
                          )}
                        >
                          <div className="flex items-start justify-between gap-2">
                            <span className="min-w-0 truncate text-[13.5px] font-semibold text-fg">
                              {item.customer || "Unnamed customer"}
                            </span>
                            <span
                              className={cn(
                                "shrink-0 rounded-[7px] px-2 py-0.5 text-[10.5px] font-medium capitalize",
                                isFinished
                                  ? "bg-[var(--w-green-tint)] text-[var(--w-green)]"
                                  : "bg-[var(--w-amber-tint)] text-[var(--w-amber)]",
                              )}
                            >
                              {item.status}
                            </span>
                          </div>
                          <p className="truncate text-[12.5px] text-muted">
                            {item.product || "Unnamed product"}
                          </p>
                          <div className="flex flex-wrap items-center justify-between gap-2 pt-0.5 text-[12px] tabular-nums">
                            <span className="text-fg font-medium">
                              {tierTotal
                                ? formatQuoteMoney(tierTotal, itemCurrency)
                                : item.headline?.status || "Unpriced"}
                            </span>
                            <span className="text-muted">
                              {item.headline?.quantity
                                ? `${item.headline.quantity} ${item.headline.unit || ""}`.trim()
                                : "—"}
                              {item.headline?.margin_pct != null
                                ? ` · ${item.headline.margin_pct}%`
                                : ""}
                            </span>
                          </div>
                          <p className="text-[11px] text-muted">
                            v{item.version} · {formatDate(item.updated_at)}
                          </p>
                        </button>
                      </li>
                    );
                  })}
                </ul>
              )}
            </aside>

            {/* Right Pane: Create Form or Active Quote Detail */}
            <div className="min-w-0">
              {creating ? (
                <QuoteCreateForm
                  onCreated={handleCreated}
                  onCancel={() => setCreating(false)}
                  showCancel={items.length > 0}
                />
              ) : detailLoading && !activeView ? (
                <div className="space-y-4" data-testid="quote-detail-loading">
                  <div className="h-44 rounded-[14px] border border-border bg-surface/60" />
                  <div className="h-64 rounded-[14px] border border-border bg-surface/50" />
                </div>
              ) : detailError && !activeView ? (
                <ErrorNotice
                  message={detailError}
                  onRetry={selectedId ? () => void loadDetail(selectedId) : undefined}
                />
              ) : activeView ? (
                <QuoteDetail
                  key={activeView.draft.id}
                  view={activeView}
                  lastChange={lastChanges[activeView.draft.id] ?? null}
                  liveFinish={liveFinishes[activeView.draft.id] ?? null}
                  onClearLastChange={() =>
                    setLastChanges((prev) => ({ ...prev, [activeView.draft.id]: null }))
                  }
                  onUpdated={handleUpdated}
                  onFinished={handleFinished}
                />
              ) : (
                <div className="rounded-[14px] border border-border bg-bg p-8 text-center text-[13.5px] text-muted">
                  Select a quote from the list or start a new draft.
                </div>
              )}
            </div>
          </div>
        )}
          </>
        )}
      </div>
    </div>
  );
}
